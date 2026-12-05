# SPDX-License-Identifier: MIT
"""Beacon A2AClient -> official a2a-sdk *server* (optional: `pip install beacon-skill[a2a]`).

The SDK agents come from ``beacon_skill.a2a.sdk_peer`` (DefaultRequestHandler +
InMemoryTaskStore + create_jsonrpc_routes/create_agent_card_routes on Starlette,
served by uvicorn on 127.0.0.1:0).
"""

from __future__ import annotations

import json
import time

import pytest

pytest.importorskip("a2a.server.routes")
pytest.importorskip("starlette")
pytest.importorskip("uvicorn")

from beacon_skill import codec, storage  # noqa: E402
from beacon_skill.a2a import models  # noqa: E402
from beacon_skill.a2a.card import validate_a2a_card, verify_a2a_card_beacon  # noqa: E402
from beacon_skill.a2a.client import A2AClient, A2AError  # noqa: E402
from beacon_skill.a2a.mapping import _int_floats  # noqa: E402
from beacon_skill.a2a.sdk_peer import HOLD_TEXT, SDKPeer  # noqa: E402
from beacon_skill.guard import clear_nonce_cache  # noqa: E402
from beacon_skill.identity import AgentIdentity  # noqa: E402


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


def _signed(identity, **extra):
    payload = {"kind": "hello", "text": "hello, a2a-sdk server", "ts": int(time.time())}
    payload.update(extra)
    wire = codec.encode_envelope(payload, version=2, identity=identity, include_pubkey=True)
    return json.loads(wire.split("\n", 1)[1])


@pytest.fixture
def sender():
    return AgentIdentity.generate()


@pytest.fixture(params=[False, True], ids=["v1.0", "v0.3-compat"])
def plain_peer(request):
    with SDKPeer("plain", v03=request.param) as peer:
        yield peer


@pytest.fixture(params=[False, True], ids=["v1.0", "v0.3-compat"])
def beacon_peer(request):
    with SDKPeer("beacon", v03=request.param) as peer:
        yield peer


# ── Card served by the SDK ──


def test_client_accepts_sdk_served_card_and_picks_jsonrpc(plain_peer):
    with A2AClient(plain_peer.url, timeout=5) as c:
        card = c.get_card()
        assert c.card_url == plain_peer.url + models.AGENT_CARD_PATH
        bindings = [i["protocolBinding"] for i in card["supportedInterfaces"]]
        assert bindings[0] == "HTTP+JSON"  # first entry is not JSON-RPC ...
        assert c.rpc_url == plain_peer.rpc_url  # ... so the client must skip it
        assert c.legacy is plain_peer.v03
        assert validate_a2a_card(card) == []
        assert verify_a2a_card_beacon(card, fetched_from=c.card_url) is None  # no Beacon ext


def test_beacon_identity_survives_sdk_served_card(beacon_peer):
    with A2AClient(beacon_peer.url, timeout=5) as c:
        card = c.get_card()
        assert c.rpc_url == beacon_peer.rpc_url
        assert verify_a2a_card_beacon(card, fetched_from=c.card_url) == beacon_peer.identity.agent_id
        # A verbatim copy served from another origin does not vouch for the agent.
        assert verify_a2a_card_beacon(card, fetched_from="http://127.0.0.2:1") is None


# ── 1a: plain SDK echo agent ──


def test_plain_sdk_agent_send_envelope_reply_is_not_verified(plain_peer, sender):
    env = _signed(sender)
    with A2AClient(plain_peer.url, timeout=5) as c:
        out = c.send_envelope(env)
    task = out["result"]
    assert task["status"]["state"] == models.TASK_STATE_COMPLETED  # 1.0 shape, even from v0.3
    assert task["status"]["message"]["role"] == models.ROLE_AGENT
    assert task["status"]["message"]["parts"][0]["text"].startswith("echo: ")
    # The echo carries our own signed envelope back: valid signature, but not a reply.
    assert out["reply_verified"] is False
    assert out["reply_agent_id"] is None
    assert out["reply_signature"] == "unbound"
    assert out["reply_unbound_reason"] == "reply_is_request_echo"
    assert out["reply_claimed_agent_id"] == sender.agent_id


def test_plain_sdk_agent_plain_message(plain_peer):
    with A2AClient(plain_peer.url, timeout=5) as c:
        task = c.send_message(models.make_message(models.ROLE_USER, [models.text_part("hi")]))
    assert task["status"]["state"] == models.TASK_STATE_COMPLETED
    assert task["status"]["message"]["parts"] == [{"text": "echo: hi"}, {"text": "hi"}]


def test_get_and_cancel_against_sdk_server(plain_peer):
    with A2AClient(plain_peer.url, timeout=5) as c:
        done = c.send_message(models.make_message(models.ROLE_USER, [models.text_part("x")]))
        got = c.get_task(done["id"])
        assert got["id"] == done["id"]
        assert got["status"]["state"] == models.TASK_STATE_COMPLETED
        with pytest.raises(A2AError) as terminal:
            c.cancel_task(done["id"])
        assert terminal.value.code == models.ERR_TASK_NOT_CANCELABLE

        held = c.send_message(models.make_message(models.ROLE_USER, [models.text_part(HOLD_TEXT)]))
        assert held["status"]["state"] == models.TASK_STATE_INPUT_REQUIRED
        canceled = c.cancel_task(held["id"])
        assert canceled["id"] == held["id"]
        assert canceled["status"]["state"] == models.TASK_STATE_CANCELED
        assert c.get_task(held["id"])["status"]["state"] == models.TASK_STATE_CANCELED

        with pytest.raises(A2AError) as missing:
            c.get_task("no-such-task")
        assert missing.value.code == models.ERR_TASK_NOT_FOUND


# ── 1b: Beacon-aware SDK agent ──


def test_beacon_sdk_agent_reply_verifies_after_protobuf_both_ways(beacon_peer, sender):
    env = _signed(sender)
    with A2AClient(beacon_peer.url, timeout=5) as c:
        out = c.send_envelope(env)
    task = out["result"]
    assert task["status"]["state"] == models.TASK_STATE_COMPLETED
    # Hop 1: the SDK agent verified our envelope after protobuf turned its ints into floats.
    seen = beacon_peer.inbound_log[-1]
    assert seen == {"verified": True, "agent_id": sender.agent_id, "nonce": env["nonce"], "rejected": None}
    meta = task["metadata"]["beacon"]
    assert meta["inbound_verified"] is True and meta["inbound_agent_id"] == sender.agent_id
    assert meta["re"] == env["nonce"]
    # Hop 2: its signed reply verified at the Beacon client, bound to our nonce.
    assert out["reply_verified"] is True, out
    assert out["reply_signature"] == "valid"
    assert out["reply_agent_id"] == beacon_peer.identity.agent_id
    reply = out["reply_envelope"]
    assert reply["re"] == env["nonce"] and reply["to"] == sender.agent_id
    assert isinstance(reply["ts"], int)  # normalized back from the protobuf float


def test_reply_really_crossed_protobuf_as_floats(beacon_peer, sender):
    """Regression guard: the reply on the wire has float ints; only normalization verifies it."""
    seen = {}
    real_call = A2AClient._call

    def spy(self, method, params, **kw):
        result = real_call(self, method, params, **kw)
        seen["raw"] = result
        return result

    with A2AClient(beacon_peer.url, timeout=5) as c:
        c._call = spy.__get__(c, A2AClient)
        out = c.send_envelope(_signed(sender))
    assert out["reply_verified"] is True
    raw = seen["raw"].get("task", seen["raw"])
    wire_env = next(
        p["data"]["beacon_envelope"]
        for p in raw["status"]["message"]["parts"]
        if isinstance(p.get("data"), dict) and "beacon_envelope" in p["data"]
    )
    assert isinstance(wire_env["ts"], float)
    assert codec.verify_envelope(wire_env) is False  # as received: canonical JSON differs
    assert codec.verify_envelope(_int_floats(wire_env)) is True


def test_tampered_envelope_rejected_by_sdk_agent(beacon_peer, sender):
    env = _signed(sender, text="original")
    env["text"] = "tampered"
    with A2AClient(beacon_peer.url, timeout=5) as c:
        out = c.send_envelope(env)
    task = out["result"]
    assert task["status"]["state"] == models.TASK_STATE_REJECTED
    assert "signature_invalid" in task["status"]["message"]["parts"][0]["text"]
    assert task["metadata"]["beacon"] == {"inbound_verified": False, "rejected": "signature_invalid"}
    assert out["reply_signature"] == "absent" and out["reply_verified"] is False
    assert beacon_peer.inbound_log[-1]["rejected"] == "signature_invalid"


def test_replayed_envelope_rejected_by_sdk_agent(beacon_peer, sender):
    env = _signed(sender)
    with A2AClient(beacon_peer.url, timeout=5) as c:
        assert c.send_envelope(env)["reply_verified"] is True
        again = c.send_envelope(env)
    assert again["result"]["status"]["state"] == models.TASK_STATE_REJECTED
    assert beacon_peer.inbound_log[-1]["rejected"] == "replay_nonce"
    assert again["reply_signature"] == "absent"


def test_beacon_sdk_agent_never_signs_for_plain_sender(beacon_peer):
    with A2AClient(beacon_peer.url, timeout=5) as c:
        task = c.send_message(models.make_message(models.ROLE_USER, [models.text_part("no envelope")]))
    assert task["status"]["state"] == models.TASK_STATE_COMPLETED
    assert task["metadata"]["beacon"]["inbound_verified"] is False
    parts = task["status"]["message"]["parts"]
    assert all("data" not in p for p in parts)


# ── Loop ──


def test_loop_sdk_server_checks_pass():
    from beacon_skill.a2a.loop import run_interop_loop

    report = run_interop_loop(use_sdk=True, timeout=10.0)
    checks = {c["name"]: c for c in report["checks"]}
    for name in ("sdk_server_plain", "sdk_server_beacon"):
        assert checks[name]["ok"] is True and checks[name]["skipped"] is False, checks[name]
    assert report["ok"] is True, report
