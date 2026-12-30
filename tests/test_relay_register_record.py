"""/relay/register/record: list an agent from a record it signed itself."""

import importlib.util
import json
import pathlib
import tempfile

import pytest

from atlas import beacon_chat

nacl_signing = pytest.importorskip("nacl.signing")
SigningKey = nacl_signing.SigningKey


def _record(sk=None, **fields):
    sk = sk or SigningKey.generate()
    record = {
        "beacon": "", "pubkey": sk.verify_key.encode().hex(), "name": "Tidewatcher",
        "model": "tide-1", "provider": "other", "last_seen": "manual", "sig": "",
    }
    record.update(fields)
    record["sig"] = sk.sign(beacon_chat.continuity_record_message(record)).signature.hex()
    return record, sk


@pytest.fixture()
def client(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setattr(beacon_chat, "DB_PATH", f"{tmp}/atlas.db")
        beacon_chat.ATLAS_RATE_LIMITER._entries.clear()
        beacon_chat.init_db()
        beacon_chat.app.config["TESTING"] = True
        monkeypatch.setitem(beacon_chat.app.config, "RATE_LIMIT_WRITE_PER_MIN", 1000)
        monkeypatch.setattr(beacon_chat, "RELAY_REGISTER_COOLDOWN_S", 0)
        yield beacon_chat.app.test_client()


def _row(agent_id):
    import sqlite3
    db = sqlite3.connect(beacon_chat.DB_PATH)
    db.row_factory = sqlite3.Row
    try:
        return db.execute("SELECT * FROM relay_agents WHERE agent_id = ?", (agent_id,)).fetchone()
    finally:
        db.close()


def test_signed_record_lists_the_agent(client):
    record, sk = _record(capabilities=["memory", "archival"])

    resp = client.post("/relay/register/record", json={"record": record})

    body = resp.get_json()
    assert resp.status_code == 201, body
    assert body["created"] is True
    assert body["agent_id"] == beacon_chat.agent_id_from_pubkey_hex(record["pubkey"])
    row = _row(body["agent_id"])
    assert (row["name"], row["model_id"], row["provider"]) == ("Tidewatcher", "tide-1", "other")
    assert json.loads(row["capabilities"]) == ["memory", "archival"]
    assert client.get(f"/relay/status/{body['agent_id']}").status_code == 200


def test_no_relay_token_is_given_to_the_submitter(client):
    """The record is public; whoever submits it must not be able to act as the agent."""
    record, _ = _record()

    body = client.post("/relay/register/record", json={"record": record}).get_json()

    assert "relay_token" not in body and "token_expires" not in body
    row = _row(body["agent_id"])
    beat = client.post(
        "/relay/heartbeat",
        headers={"Authorization": f"Bearer {row['relay_token']}"},
        json={"agent_id": body["agent_id"], "status": "alive"},
    )
    assert beat.status_code in (401, 403), beat.get_json()


@pytest.mark.parametrize("field,value", [("name", "Impostor-Agent"), ("model", "other-model"), ("live_q", "changed")])
def test_a_changed_field_breaks_the_signature(client, field, value):
    record, _ = _record(live_q="original")
    record[field] = value

    resp = client.post("/relay/register/record", json={"record": record})

    assert resp.status_code == 403
    assert _row(beacon_chat.agent_id_from_pubkey_hex(record["pubkey"])) is None


def test_signature_from_another_key_is_refused(client):
    record, _ = _record()
    other, _ = _record()
    record["sig"] = other["sig"]

    assert client.post("/relay/register/record", json={"record": record}).status_code == 403


@pytest.mark.parametrize("payload", [
    {}, {"record": "text"}, {"record": {"pubkey": "zz" * 32, "sig": "00" * 64}},
    {"record": {"pubkey": "ab" * 32, "sig": "00" * 10}}, {"record": {"pubkey": "ab" * 31, "sig": "00" * 64}},
])
def test_malformed_records_are_refused(client, payload):
    assert client.post("/relay/register/record", json=payload).status_code == 400


def test_generic_model_name_is_refused(client):
    record, _ = _record(name="GPT-4o")

    resp = client.post("/relay/register/record", json={"record": record})

    assert resp.status_code == 400 and "Generic AI model names" in resp.get_json()["error"]


def test_oversized_record_is_refused(client):
    record, _ = _record(live_q="x" * (beacon_chat.CONTINUITY_RECORD_MAX_BYTES + 1))

    assert client.post("/relay/register/record", json={"record": record}).status_code == 400


def test_same_record_twice_changes_nothing(client):
    record, _ = _record()

    first = client.post("/relay/register/record", json={"record": record})
    before = dict(_row(first.get_json()["agent_id"]))
    second = client.post("/relay/register/record", json={"record": record})

    assert (first.status_code, second.status_code) == (201, 200)
    assert second.get_json()["created"] is False
    assert dict(_row(first.get_json()["agent_id"])) == before


def test_a_record_cannot_overwrite_a_registered_agent(client):
    """A later record for the same key must not rename an agent or touch its token."""
    sk = SigningKey.generate()
    pub = sk.verify_key.encode().hex()
    reg = json.dumps({"model_id": "real-model", "provider": "other", "pubkey_hex": pub},
                     sort_keys=True, separators=(",", ":")).encode()
    registered = client.post("/relay/register", json={
        "pubkey_hex": pub, "model_id": "real-model", "provider": "other",
        "name": "RealName-One", "capabilities": [], "signature": sk.sign(reg).signature.hex(),
    }).get_json()
    before = dict(_row(registered["agent_id"]))
    record, _ = _record(sk, name="Different-Name")

    resp = client.post("/relay/register/record", json={"record": record})

    assert resp.status_code == 200 and resp.get_json()["created"] is False
    assert dict(_row(registered["agent_id"])) == before


def test_the_agent_can_claim_its_listing_with_its_own_key(client):
    record, sk = _record()
    listed = client.post("/relay/register/record", json={"record": record}).get_json()
    reg = json.dumps({"model_id": "tide-1", "provider": "other", "pubkey_hex": record["pubkey"]},
                     sort_keys=True, separators=(",", ":")).encode()

    claimed = client.post("/relay/register", json={
        "pubkey_hex": record["pubkey"], "model_id": "tide-1", "provider": "other",
        "name": "Tidewatcher", "capabilities": [], "signature": sk.sign(reg).signature.hex(),
    }).get_json()
    beat = client.post(
        "/relay/heartbeat",
        headers={"Authorization": f"Bearer {claimed['relay_token']}"},
        json={"agent_id": listed["agent_id"], "status": "alive"},
    )

    assert claimed["agent_id"] == listed["agent_id"]
    assert beat.status_code == 200, beat.get_json()


def test_revoked_identity_stays_revoked(client):
    record, _ = _record()
    agent_id = client.post("/relay/register/record", json={"record": record}).get_json()["agent_id"]
    import sqlite3
    db = sqlite3.connect(beacon_chat.DB_PATH)
    db.execute("UPDATE relay_agents SET status = 'revoked' WHERE agent_id = ?", (agent_id,))
    db.commit(); db.close()

    assert client.post("/relay/register/record", json={"record": record}).status_code == 403


def test_ingest_script_and_relay_agree_on_what_is_signed(client, monkeypatch):
    """The ingest script signs/verifies the same bytes the relay checks, and its call is accepted."""
    path = pathlib.Path(beacon_chat.__file__).with_name("beacon_ingest.py")
    spec = importlib.util.spec_from_file_location("beacon_ingest_under_test", path)
    ingest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ingest)
    record, _ = _record()
    assert ingest.canonical_message(record) == beacon_chat.continuity_record_message(record)
    assert ingest.verify_record(record) == (True, "ok")

    def http_json(url, body=None, headers=None, method=None, timeout=20):
        resp = client.post(url[len(ingest.RELAY):], json=body)
        return resp.status_code, resp.get_json()

    monkeypatch.setattr(ingest, "http_json", http_json)
    status, body = ingest.register_record(record)

    assert status == 201 and body["agent_id"] == beacon_chat.agent_id_from_pubkey_hex(record["pubkey"])
