# SPDX-License-Identifier: MIT
"""Beacon A2AClient against a stub peer that speaks only A2A v0.3.

The stub (Flask on werkzeug, 127.0.0.1:0) mimics a v0.3 agent: the card is
served only at the legacy ``/.well-known/agent.json`` with a top-level ``url``
and ``protocolVersion: "0.3.0"``; JSON-RPC methods are ``message/send``,
``tasks/get``, ``tasks/cancel`` (1.0 names get -32601); parts and objects
carry ``kind`` discriminators; roles and task states are lowercase
(``"agent"``, ``"completed"``); ``message/send`` returns the bare Task.
"""

from __future__ import annotations

import json
import threading
import time
import uuid

import pytest
from flask import Flask, jsonify, request
from werkzeug.serving import make_server

from beacon_skill import codec, storage
from beacon_skill.a2a import models
from beacon_skill.a2a.client import A2AClient, A2AError
from beacon_skill.guard import clear_nonce_cache
from beacon_skill.identity import AgentIdentity

HOLD = "please hold"
V03_TERMINAL = {"completed", "failed", "canceled", "rejected"}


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
    payload = {"kind": "hello", "text": "hi from beacon", "ts": int(time.time())}
    payload.update(extra)
    wire = codec.encode_envelope(payload, version=2, identity=identity, include_pubkey=True)
    return json.loads(wire.split("\n", 1)[1])


class V03Peer:
    """Minimal v0.3 A2A agent. With ``identity`` it answers Beacon envelopes signed."""

    def __init__(self, identity=None):
        self.identity = identity
        self.tasks = {}
        self.requests = []
        self.app = self._make_app()
        self._srv = make_server("127.0.0.1", 0, self.app, threaded=True)
        self.url = "http://127.0.0.1:%d" % self._srv.server_port
        self._t = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._srv.shutdown()
        self._t.join(5)

    def card(self):
        return {
            "name": "v03-stub",
            "description": "A2A v0.3 stub peer",
            "url": self.url + "/rpc",
            "preferredTransport": "JSONRPC",
            "protocolVersion": "0.3.0",
            "version": "0.0.1",
            "capabilities": {"streaming": False},
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain"],
            "skills": [{"id": "echo", "name": "Echo", "description": "echo", "tags": ["echo"]}],
        }

    def _agent_msg(self, parts, task_id, context_id):
        return {"kind": "message", "messageId": str(uuid.uuid4()), "role": "agent",
                "parts": parts, "taskId": task_id, "contextId": context_id}

    def _send(self, params):
        msg = params["message"]
        assert msg.get("kind") == "message" and msg.get("role") == "user"
        assert all("kind" in p for p in msg["parts"])
        task_id, context_id = str(uuid.uuid4()), msg.get("contextId") or str(uuid.uuid4())
        text = "\n".join(p["text"] for p in msg["parts"] if p["kind"] == "text")
        env = next((p["data"]["beacon_envelope"] for p in msg["parts"]
                    if p["kind"] == "data" and "beacon_envelope" in p.get("data", {})), None)
        state = "completed"
        parts = [{"kind": "text", "text": "v0.3 echo: " + text}]
        if text == HOLD:
            state = "input-required"
        elif env is not None and self.identity is not None:
            if codec.verify_envelope(env) is not True:
                state = "rejected"
                parts = [{"kind": "text", "text": "signature invalid"}]
            else:
                wire = codec.encode_envelope(
                    {"kind": "a2a_ack", "text": "ack from v0.3", "ts": int(time.time()),
                     "re": env["nonce"], "to": env["agent_id"]},
                    version=2, identity=self.identity, include_pubkey=True)
                reply = json.loads(wire.split("\n", 1)[1])
                parts = [{"kind": "text", "text": "ack"},
                         {"kind": "data", "data": {"beacon_envelope": reply}}]
        task = {
            "kind": "task", "id": task_id, "contextId": context_id,
            "status": {"state": state, "message": self._agent_msg(parts, task_id, context_id),
                       "timestamp": "2026-12-05T00:00:00Z"},
            "history": [msg],
        }
        self.tasks[task_id] = task
        return task

    def _make_app(self):
        app = Flask("v03-stub")

        @app.get("/.well-known/agent.json")
        def card():
            return jsonify(self.card())

        @app.post("/rpc")
        def rpc():
            body = request.get_json()
            self.requests.append({"headers": dict(request.headers), "body": body})
            rid, method, params = body.get("id"), body.get("method"), body.get("params") or {}

            def err(code, message):
                return jsonify({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})

            if method == "message/send":
                return jsonify({"jsonrpc": "2.0", "id": rid, "result": self._send(params)})
            if method in ("tasks/get", "tasks/cancel"):
                task = self.tasks.get(params.get("id"))
                if task is None:
                    return err(-32001, "Task not found")
                if method == "tasks/cancel":
                    if task["status"]["state"] in V03_TERMINAL:
                        return err(-32002, "Task cannot be canceled")
                    task["status"] = {"state": "canceled"}
                return jsonify({"jsonrpc": "2.0", "id": rid, "result": task})
            return err(-32601, "Method not found: %s" % method)

        return app


@pytest.fixture
def sender():
    return AgentIdentity.generate()


def test_legacy_card_path_and_top_level_url():
    with V03Peer() as peer, A2AClient(peer.url, timeout=5) as c:
        card = c.get_card()
        assert card["protocolVersion"] == "0.3.0"
        assert c.card_url == peer.url + "/.well-known/agent.json"  # agent-card.json is 404
        assert c.rpc_url == peer.url + "/rpc"
        assert c.legacy is True


def test_wire_is_v03(sender):
    with V03Peer() as peer, A2AClient(peer.url, timeout=5) as c:
        c.send_envelope(_signed(sender))
        req = peer.requests[-1]
    body = req["body"]
    assert body["method"] == "message/send"
    assert "configuration" not in body["params"]
    msg = body["params"]["message"]
    assert msg["kind"] == "message" and msg["role"] == "user"
    assert [p["kind"] for p in msg["parts"]] == ["text", "data"]
    # A v0.3 handler checks A2A-Version against 0.3; announcing 1.0 would be refused.
    assert req["headers"]["A2A-Version"] == "0.3"
    assert models.BEACON_EXTENSION_URI in req["headers"]["X-A2A-Extensions"]
    assert models.BEACON_EXTENSION_URI in req["headers"]["A2A-Extensions"]


def test_v03_results_are_returned_in_the_1_0_shape(sender):
    with V03Peer() as peer, A2AClient(peer.url, timeout=5) as c:
        task = c.send_message(models.make_message(models.ROLE_USER, [models.text_part("hey")]))
    assert "kind" not in task
    assert task["status"]["state"] == models.TASK_STATE_COMPLETED  # was "completed"
    msg = task["status"]["message"]
    assert msg["role"] == models.ROLE_AGENT and "kind" not in msg  # was "agent"
    assert msg["parts"] == [{"text": "v0.3 echo: hey"}]
    assert task["history"][0]["role"] == models.ROLE_USER


def test_signed_round_trip_with_v03_peer(sender):
    responder = AgentIdentity.generate()
    env = _signed(sender)
    with V03Peer(responder) as peer, A2AClient(peer.url, timeout=5) as c:
        out = c.send_envelope(env)
    assert out["reply_verified"] is True, out
    assert out["reply_signature"] == "valid"
    assert out["reply_agent_id"] == responder.agent_id
    assert out["reply_envelope"]["re"] == env["nonce"]
    assert out["result"]["status"]["state"] == models.TASK_STATE_COMPLETED


def test_v03_peer_tampered_envelope_is_rejected_without_reply(sender):
    env = _signed(sender)
    env["text"] = "tampered"
    with V03Peer(AgentIdentity.generate()) as peer, A2AClient(peer.url, timeout=5) as c:
        out = c.send_envelope(env)
    assert out["result"]["status"]["state"] == models.TASK_STATE_REJECTED
    assert out["reply_signature"] == "absent" and out["reply_verified"] is False


def test_get_and_cancel_with_v03_peer():
    with V03Peer() as peer, A2AClient(peer.url, timeout=5) as c:
        done = c.send_message(models.make_message(models.ROLE_USER, [models.text_part("x")]))
        assert c.get_task(done["id"])["status"]["state"] == models.TASK_STATE_COMPLETED
        assert peer.requests[-1]["body"]["method"] == "tasks/get"
        with pytest.raises(A2AError) as terminal:
            c.cancel_task(done["id"])
        assert terminal.value.code == models.ERR_TASK_NOT_CANCELABLE

        held = c.send_message(models.make_message(models.ROLE_USER, [models.text_part(HOLD)]))
        assert held["status"]["state"] == models.TASK_STATE_INPUT_REQUIRED  # was "input-required"
        canceled = c.cancel_task(held["id"])
        assert peer.requests[-1]["body"]["method"] == "tasks/cancel"
        assert canceled["status"]["state"] == models.TASK_STATE_CANCELED

        with pytest.raises(A2AError) as missing:
            c.get_task("nope")
        assert missing.value.code == models.ERR_TASK_NOT_FOUND


def test_unknown_v03_state_is_left_as_received():
    """v0.3 "unknown" has no 1.0 equivalent; the client must not invent one."""
    with V03Peer() as peer, A2AClient(peer.url, timeout=5) as c:
        done = c.send_message(models.make_message(models.ROLE_USER, [models.text_part("x")]))
        peer.tasks[done["id"]]["status"] = {"state": "unknown"}
        assert c.get_task(done["id"])["status"]["state"] == "unknown"


def test_loop_peer_mode_against_v03_peer():
    from beacon_skill.a2a.loop import run_interop_loop

    with V03Peer() as peer:
        report = run_interop_loop(peer_url=peer.url, timeout=10.0)
    checks = {c["name"]: c for c in report["checks"]}
    assert checks["plain_message"]["ok"] is True
    assert checks["response_shape"]["ok"] is True, checks["response_shape"]
    # A v0.3 card (top-level url, no supportedInterfaces) is judged by the v0.3 rules.
    assert checks["card_valid"]["ok"] is True, checks["card_valid"]
    assert checks["card_valid"]["detail"] == "valid (v0.3 card)"
