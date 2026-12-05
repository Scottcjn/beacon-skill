# SPDX-License-Identifier: MIT
"""A2A JSON-RPC server (beacon_skill.a2a.server) via Flask's test_client."""

from __future__ import annotations

import json
import time

import pytest

from beacon_skill import codec, storage
from beacon_skill.a2a import models
from beacon_skill.a2a.mapping import envelope_to_message, extract_envelope
from beacon_skill.a2a.server import A2AServer, create_a2a_app
from beacon_skill.guard import clear_nonce_cache
from beacon_skill.identity import AgentIdentity

BASE = "http://agent.test"


@pytest.fixture(autouse=True)
def beacon_dir(tmp_path, monkeypatch):
    d = tmp_path / ".beacon"
    d.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("BEACON_INBOX_PATH", raising=False)
    monkeypatch.setattr(storage, "_dir", lambda: d)
    clear_nonce_cache()
    return d


@pytest.fixture
def server_ident():
    return AgentIdentity.generate()


@pytest.fixture
def sender():
    return AgentIdentity.generate()


@pytest.fixture
def app(server_ident):
    return create_a2a_app(server_ident, url=BASE, name="srv")


@pytest.fixture
def client(app):
    return app.test_client()


def signed(identity, include_pubkey=True, **extra):
    payload = {"kind": "hello", "text": "hi", "ts": int(time.time())}
    payload.update(extra)
    wire = codec.encode_envelope(payload, version=2, identity=identity, include_pubkey=include_pubkey)
    return json.loads(wire.split("\n", 1)[1])


def rpc(client, method, params=None, req_id="r1", headers=None, raw=None):
    if raw is None:
        body = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            body["params"] = params
        raw = json.dumps(body)
    resp = client.post("/a2a", data=raw, content_type="application/json", headers=headers or {})
    return resp.status_code, resp.get_json()


def send(client, message, **kw):
    return rpc(client, "SendMessage", {"message": message, "configuration": {}}, **kw)


def err_code(body):
    assert "error" in body, body
    assert "result" not in body
    return body["error"]["code"]


def plain_msg(text="hello", n_parts=1):
    return models.make_message(models.ROLE_USER, [models.text_part(f"{text}{i}") for i in range(n_parts)])


# ── Card ──


@pytest.mark.parametrize("path", [models.AGENT_CARD_PATH] + list(models.LEGACY_AGENT_CARD_PATHS))
def test_card_served_on_current_and_legacy_paths(client, path, server_ident):
    from beacon_skill.a2a.card import validate_a2a_card, verify_a2a_card_beacon

    resp = client.get(path)
    assert resp.status_code == 200
    card = resp.get_json()
    assert validate_a2a_card(card) == []
    assert card["supportedInterfaces"][0]["url"] == BASE + "/a2a"
    assert verify_a2a_card_beacon(card) == server_ident.agent_id


def test_card_follows_url_change(app, client):
    app.config["A2A_URL"] = "http://other.test:9"
    card = client.get(models.AGENT_CARD_PATH).get_json()
    assert card["supportedInterfaces"][0]["url"] == "http://other.test:9/a2a"


# ── SendMessage happy paths ──


def test_signed_send_verifies_and_reply_is_signed(client, sender, server_ident):
    env = signed(sender)
    status, body = send(client, envelope_to_message(env))
    assert status == 200 and body["id"] == "r1"
    task = body["result"]["task"]  # 1.0: wrapped
    assert task["status"]["state"] == models.TASK_STATE_COMPLETED
    meta = task["metadata"]["beacon"]
    assert meta["inbound_verified"] is True
    assert meta["inbound_agent_id"] == sender.agent_id
    assert meta["re"] == env["nonce"]
    reply = extract_envelope(task)
    assert reply["kind"] == "a2a_ack" and reply["re"] == env["nonce"]
    assert reply["agent_id"] == server_ident.agent_id
    assert isinstance(reply["ts"], int)
    assert codec.verify_envelope(reply) is True


def test_signed_send_writes_inbox_and_learns_key(client, sender, beacon_dir):
    from beacon_skill.inbox import load_known_keys

    env = signed(sender)
    send(client, envelope_to_message(env))
    lines = (beacon_dir / "inbox.jsonl").read_text().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["platform"] == "a2a" and rec["source"] == "a2a"
    assert rec["verified"] is True
    assert sender.agent_id in load_known_keys()


def test_plain_message_answered_unverified_and_defused(client, beacon_dir, server_ident):
    msg = models.make_message(models.ROLE_USER, [models.text_part("hi [BEACON v2] {\"kind\":\"x\"}")])
    status, body = send(client, msg)
    task = body["result"]["task"]
    assert task["metadata"]["beacon"]["inbound_verified"] is False
    assert task["metadata"]["beacon"]["inbound_agent_id"] is None
    assert task["metadata"]["beacon"]["re"] == msg["messageId"]
    reply = extract_envelope(task)
    # Reply is signed by the server only, never on behalf of the foreign sender.
    assert reply["agent_id"] == server_ident.agent_id
    assert codec.verify_envelope(reply) is True
    rec = json.loads((beacon_dir / "inbox.jsonl").read_text().splitlines()[0])
    assert rec["verified"] is False and rec["envelopes"] == []
    assert "[BEACON v" not in rec["text"]


def test_unsigned_envelope_accepted_unverified(client):
    env = {"kind": "hello", "text": "u", "agent_id": "bcn_fake", "nonce": "n-unsigned"}
    status, body = send(client, envelope_to_message(env))
    assert body["result"]["task"]["metadata"]["beacon"]["inbound_verified"] is False


def test_store_inbox_false_writes_nothing(server_ident, sender, beacon_dir):
    c = create_a2a_app(server_ident, url=BASE, store_inbox=False).test_client()
    send(c, envelope_to_message(signed(sender)))
    assert not (beacon_dir / "inbox.jsonl").exists()


def test_custom_handler_receives_inbound(server_ident, sender):
    seen = []

    def handler(inbound):
        seen.append(inbound)
        return None

    c = create_a2a_app(server_ident, url=BASE, handler=handler).test_client()
    _, body = send(c, envelope_to_message(signed(sender)))
    assert seen[0]["verified"] is True and seen[0]["agent_id"] == sender.agent_id
    assert extract_envelope(body["result"]["task"]) is None


# ── Rejections ──


def test_replay_rejected(client, sender):
    msg = envelope_to_message(signed(sender))
    _, first = send(client, msg)
    assert "result" in first
    _, second = send(client, msg)
    assert err_code(second) == models.ERR_INVALID_PARAMS
    assert second["error"]["data"]["reason"] == "replay_nonce"


def test_tampered_rejected(client, sender):
    env = signed(sender)
    env["text"] = "tampered"
    _, body = send(client, envelope_to_message(env))
    assert err_code(body) == models.ERR_INVALID_PARAMS
    assert body["error"]["data"]["reason"] == "signature_invalid"


def test_stale_rejected(client, sender):
    env = signed(sender, ts=int(time.time()) - 3600)
    _, body = send(client, envelope_to_message(env))
    assert err_code(body) == models.ERR_INVALID_PARAMS
    assert body["error"]["data"]["reason"] == "stale_ts"


def test_missing_ts_rejected(client, sender):
    wire = codec.encode_envelope({"kind": "hello"}, version=2, identity=sender, include_pubkey=True)
    env = json.loads(wire.split("\n", 1)[1])
    _, body = send(client, envelope_to_message(env))
    assert body["error"]["data"]["reason"] == "missing_ts"


def test_signed_but_unverifiable_rejected(client, sender):
    env = signed(sender, include_pubkey=False)
    _, body = send(client, envelope_to_message(env))
    assert err_code(body) == models.ERR_INVALID_PARAMS
    assert body["error"]["data"]["reason"] == "signature_unverifiable"


# ── Tasks ──


def test_get_task_and_unknown_task(client, sender):
    _, body = send(client, envelope_to_message(signed(sender)))
    tid = body["result"]["task"]["id"]
    _, got = rpc(client, "GetTask", {"id": tid})
    assert got["result"]["id"] == tid  # bare Task for GetTask
    assert "task" not in got["result"]
    _, missing = rpc(client, "GetTask", {"id": "nope"})
    assert err_code(missing) == models.ERR_TASK_NOT_FOUND
    _, bad = rpc(client, "GetTask", {"id": ""})
    assert err_code(bad) == models.ERR_INVALID_PARAMS


def test_cancel_terminal_and_unknown(client):
    _, body = send(client, plain_msg())
    tid = body["result"]["task"]["id"]
    _, c = rpc(client, "CancelTask", {"id": tid})
    assert err_code(c) == models.ERR_TASK_NOT_CANCELABLE
    assert c["error"]["data"]["state"] == models.TASK_STATE_COMPLETED
    _, u = rpc(client, "CancelTask", {"id": "nope"})
    assert err_code(u) == models.ERR_TASK_NOT_FOUND


def test_cancel_working_task(app, client):
    store = app.extensions["beacon_a2a"]["tasks"]
    store.put(models.make_task(task_id="w1", state="working"))
    _, body = rpc(client, "CancelTask", {"id": "w1"})
    assert body["result"]["status"]["state"] == models.TASK_STATE_CANCELED
    _, again = rpc(client, "CancelTask", {"id": "w1"})
    assert err_code(again) == models.ERR_TASK_NOT_CANCELABLE


def test_task_store_bound_evicts_oldest(server_ident):
    c = create_a2a_app(server_ident, url=BASE, max_tasks=2, store_inbox=False).test_client()
    ids = [send(c, plain_msg())[1]["result"]["task"]["id"] for _ in range(3)]
    assert err_code(rpc(c, "GetTask", {"id": ids[0]})[1]) == models.ERR_TASK_NOT_FOUND
    for tid in ids[1:]:
        assert rpc(c, "GetTask", {"id": tid})[1]["result"]["id"] == tid


# ── Legacy (v0.3) method aliases ──


def test_legacy_aliases_answer_in_v03_shape(client):
    legacy_msg = {
        "kind": "message",
        "messageId": "legacy-1",
        "role": "user",
        "parts": [{"kind": "text", "text": "hi"}],
    }
    _, body = rpc(client, "message/send", {"message": legacy_msg})
    task = body["result"]
    assert task["kind"] == "task"  # bare, v0.3 shape
    assert task["status"]["state"] == "completed"
    smsg = task["status"]["message"]
    assert smsg["kind"] == "message" and smsg["role"] == "agent"
    assert all("kind" in p for p in smsg["parts"])

    _, got = rpc(client, "tasks/get", {"id": task["id"]})
    assert got["result"]["kind"] == "task" and got["result"]["status"]["state"] == "completed"
    _, c = rpc(client, "tasks/cancel", {"id": task["id"]})
    assert err_code(c) == models.ERR_TASK_NOT_CANCELABLE
    # The 1.0 GetTask sees the same task in the 1.0 shape.
    _, cur = rpc(client, "GetTask", {"id": task["id"]})
    assert cur["result"]["status"]["state"] == models.TASK_STATE_COMPLETED
    assert "kind" not in cur["result"]


# ── JSON-RPC error paths ──


@pytest.mark.parametrize(
    "raw, code",
    [
        ("{not json", models.ERR_PARSE),
        (b"\xff\xfe", models.ERR_PARSE),
        ("[]", models.ERR_INVALID_REQUEST),
        ('[{"jsonrpc":"2.0","id":1,"method":"GetTask","params":{"id":"x"}}]', models.ERR_INVALID_REQUEST),
        ('"string"', models.ERR_INVALID_REQUEST),
        ('{"jsonrpc":"1.0","id":1,"method":"GetTask"}', models.ERR_INVALID_REQUEST),
        ('{"id":1,"method":"GetTask"}', models.ERR_INVALID_REQUEST),
        ('{"jsonrpc":"2.0","id":true,"method":"GetTask"}', models.ERR_INVALID_REQUEST),
        ('{"jsonrpc":"2.0","id":1.5,"method":"GetTask"}', models.ERR_INVALID_REQUEST),
        ('{"jsonrpc":"2.0","id":{},"method":"GetTask"}', models.ERR_INVALID_REQUEST),
        ('{"jsonrpc":"2.0","id":1}', models.ERR_INVALID_REQUEST),
        ('{"jsonrpc":"2.0","id":1,"method":5}', models.ERR_INVALID_REQUEST),
        ('{"jsonrpc":"2.0","id":1,"method":"Nope"}', models.ERR_METHOD_NOT_FOUND),
        # Streaming is on by default, so a missing message is an invalid-params error
        # (streaming=False -> -32004 is covered in test_a2a_streaming.py).
        ('{"jsonrpc":"2.0","id":1,"method":"SendStreamingMessage","params":{}}', models.ERR_INVALID_PARAMS),
        ('{"jsonrpc":"2.0","id":1,"method":"SubscribeToTask","params":{}}', models.ERR_UNSUPPORTED_OPERATION),
        ('{"jsonrpc":"2.0","id":1,"method":"ListTasks","params":{}}', models.ERR_UNSUPPORTED_OPERATION),
        ('{"jsonrpc":"2.0","id":1,"method":"GetTask","params":["x"]}', models.ERR_INVALID_PARAMS),
        ('{"jsonrpc":"2.0","id":1,"method":"GetTask","params":{}}', models.ERR_INVALID_PARAMS),
        ('{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{}}', models.ERR_INVALID_PARAMS),
        ('{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":"x"}}', models.ERR_INVALID_PARAMS),
        (
            '{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":'
            '{"message":{"messageId":"m","role":"ROLE_USER","parts":[{"text":"a"}]},"configuration":[]}}',
            models.ERR_INVALID_PARAMS,
        ),
    ],
)
def test_jsonrpc_error_paths(client, raw, code):
    status, body = rpc(client, None, raw=raw)
    assert status == 200
    assert body["jsonrpc"] == "2.0"
    assert err_code(body) == code
    assert "Traceback" not in json.dumps(body)


def test_error_echoes_request_id(client):
    _, body = rpc(client, "Nope", {}, req_id=42)
    assert body["id"] == 42
    _, body = rpc(client, None, raw="{bad")
    assert body["id"] is None


def test_notification_without_id_is_answered_with_null_id(client):
    raw = json.dumps({"jsonrpc": "2.0", "method": "GetTask", "params": {"id": "x"}})
    _, body = rpc(client, None, raw=raw)
    assert body["id"] is None and err_code(body) == models.ERR_TASK_NOT_FOUND


def test_too_many_parts(server_ident):
    c = create_a2a_app(server_ident, url=BASE, max_parts=3, store_inbox=False).test_client()
    assert "result" in send(c, plain_msg(n_parts=3))[1]
    _, body = send(c, plain_msg(n_parts=4))
    assert err_code(body) == models.ERR_INVALID_PARAMS
    assert "too many parts" in body["error"]["message"]


def test_default_part_bound_is_32(client):
    assert "result" in send(client, plain_msg(n_parts=32))[1]
    assert err_code(send(client, plain_msg(n_parts=33))[1]) == models.ERR_INVALID_PARAMS


def test_body_bound(server_ident):
    c = create_a2a_app(server_ident, url=BASE, max_body=2000, store_inbox=False).test_client()
    small = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": plain_msg()}}
    )
    assert len(small) < 2000
    status, body = rpc(c, None, raw=small)
    assert status == 200 and "result" in body
    big = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
         "params": {"message": plain_msg(text="x" * 3000)}}
    )
    status, body = rpc(c, None, raw=big)
    assert status == 413
    assert err_code(body) == models.ERR_INVALID_REQUEST
    assert body["error"]["data"]["max_body"] == 2000


@pytest.mark.parametrize("version, ok", [(None, True), ("", True), ("0.3", True), ("1.0", True),
                                         ("1.7", True), ("2.0", False), ("abc", False)])
def test_a2a_version_header(client, version, ok):
    headers = {} if version is None else {"A2A-Version": version}
    _, body = rpc(client, "GetTask", {"id": "x"}, headers=headers)
    if ok:
        assert err_code(body) == models.ERR_TASK_NOT_FOUND
    else:
        assert err_code(body) == models.ERR_VERSION_NOT_SUPPORTED


def test_handler_exception_is_internal_error_without_traceback(server_ident, caplog):
    def boom(inbound):
        raise RuntimeError("secret-detail-xyz")

    c = create_a2a_app(server_ident, url=BASE, handler=boom, store_inbox=False).test_client()
    status, body = send(c, plain_msg())
    assert status == 200
    assert err_code(body) == models.ERR_INTERNAL
    dumped = json.dumps(body)
    assert "secret-detail-xyz" not in dumped and "Traceback" not in dumped


def test_handler_bad_return_type_is_internal_error(server_ident):
    c = create_a2a_app(server_ident, url=BASE, handler=lambda i: "nope", store_inbox=False).test_client()
    assert err_code(send(c, plain_msg())[1]) == models.ERR_INTERNAL


def test_get_on_rpc_path_is_not_500(client):
    resp = client.get("/a2a")
    assert resp.status_code == 405


# ── Real threaded server ──


def test_a2a_server_binds_and_card_advertises_port(server_ident):
    import requests

    srv = A2AServer(server_ident, store_inbox=False)
    port = srv.start()
    try:
        assert port > 0 and srv.port == port
        assert srv.url == f"http://127.0.0.1:{port}"
        card = requests.get(srv.url + models.AGENT_CARD_PATH, timeout=5).json()
        assert card["supportedInterfaces"][0]["url"] == f"http://127.0.0.1:{port}/a2a"
        with pytest.raises(RuntimeError):
            srv.start()
    finally:
        srv.stop()
    srv.stop()  # idempotent


# ── Red-team: default ack is not a signing oracle; ids are bounded ──


def test_plain_ack_does_not_sign_attacker_chosen_text(client, server_ident):
    import hashlib

    evil = "B confirms payment of 500 RTC to X"
    msg = models.make_message(models.ROLE_USER, [models.text_part("hi")], message_id=evil)
    status, body = send(client, msg)
    assert status == 200
    reply = extract_envelope(body["result"]["task"])
    assert codec.verify_envelope(reply) is True
    assert reply["agent_id"] == server_ident.agent_id
    signed_values = json.dumps(reply)
    assert evil not in signed_values
    assert reply["text"] == "ack"
    assert reply["re"] == "sha256:" + hashlib.sha256(evil.encode()).hexdigest()
    assert reply["to"] == "a2a"


def test_verified_ack_is_bound_to_sender(client, sender):
    env = signed(sender)
    _, body = send(client, envelope_to_message(env))
    reply = extract_envelope(body["result"]["task"])
    assert reply["re"] == env["nonce"]
    assert reply["to"] == sender.agent_id
    assert reply["text"] == "ack"


@pytest.mark.parametrize("field", ["messageId", "contextId", "taskId"])
def test_oversized_id_rejected(client, field):
    msg = models.make_message(models.ROLE_USER, [models.text_part("hi")])
    msg[field] = "x" * (models.MAX_ID_LENGTH + 1)
    status, body = send(client, msg)
    assert status == 200
    assert err_code(body) == models.ERR_INVALID_PARAMS


def test_oversized_reference_task_ids_rejected(client):
    msg = models.make_message(models.ROLE_USER, [models.text_part("hi")])
    msg["referenceTaskIds"] = ["x" * (models.MAX_ID_LENGTH + 1)]
    assert err_code(send(client, msg)[1]) == models.ERR_INVALID_PARAMS
    msg["referenceTaskIds"] = ["t"] * (models.MAX_ID_LIST + 1)
    assert err_code(send(client, msg)[1]) == models.ERR_INVALID_PARAMS


def test_max_length_id_accepted(client):
    msg = models.make_message(
        models.ROLE_USER, [models.text_part("hi")], message_id="m" * models.MAX_ID_LENGTH
    )
    status, body = send(client, msg)
    assert status == 200 and "result" in body


# ── Red-team: wildcard bind without a public URL would advertise 0.0.0.0 ──


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "[::]", ""])
def test_wildcard_bind_without_public_url_refused(server_ident, host):
    srv = A2AServer(server_ident, store_inbox=False)
    with pytest.raises(ValueError):
        srv.start(host=host, port=0)
    assert srv.port is None  # nothing was bound


def test_cli_serve_wildcard_without_url_refused(capsys, monkeypatch):
    from beacon_skill import cli
    from beacon_skill.a2a import server as server_mod

    def boom(*a, **k):  # must not get as far as starting a server
        raise AssertionError("server started")

    monkeypatch.setattr(server_mod.A2AServer, "start", boom)
    with pytest.raises(SystemExit) as ei:
        cli.main(["a2a", "serve", "--host", "0.0.0.0", "--port", "0"])
    assert ei.value.code == 2
    assert "--url" in capsys.readouterr().err
