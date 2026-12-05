# SPDX-License-Identifier: MIT
"""A2A client (beacon_skill.a2a.client) against a real A2AServer on 127.0.0.1:0."""

from __future__ import annotations

import json
import time

import pytest

from beacon_skill import codec, storage
from beacon_skill.a2a import models
from beacon_skill.a2a.client import A2AClient, A2AError
from beacon_skill.a2a.mapping import envelope_to_message
from beacon_skill.a2a.server import A2AServer
from beacon_skill.guard import clear_nonce_cache
from beacon_skill.identity import AgentIdentity
from beacon_skill.transports import A2ATransport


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


def signed(identity, include_pubkey=True, **extra):
    payload = {"kind": "hello", "text": "hi", "ts": int(time.time())}
    payload.update(extra)
    wire = codec.encode_envelope(payload, version=2, identity=identity, include_pubkey=include_pubkey)
    return json.loads(wire.split("\n", 1)[1])


def _start(handler=None, setup=None):
    ident = AgentIdentity.generate()
    srv = A2AServer(ident, handler=handler, store_inbox=False)
    if setup is not None:
        setup(srv.app)
    srv.start()
    return srv, ident


@pytest.fixture
def server():
    srv, ident = _start()
    yield srv, ident
    srv.stop()


@pytest.fixture
def sender():
    return AgentIdentity.generate()


# ── Happy path ──


def test_card_and_rpc_url(server):
    srv, ident = server
    with A2AClient(srv.url, timeout=5) as c:
        card = c.get_card()
        assert card["name"]
        assert c.rpc_url == srv.url + "/a2a"
        assert c.legacy is False
        assert c.get_card() is card  # cached


def test_send_envelope_round_trip(server, sender):
    srv, ident = server
    env = signed(sender)
    with A2AClient(srv.url, timeout=5) as c:
        out = c.send_envelope(env)
    assert out["reply_verified"] is True
    assert out["reply_signature"] == "valid"
    assert out["reply_agent_id"] == ident.agent_id
    assert out["reply_envelope"]["re"] == env["nonce"]
    task = out["result"]
    assert task["status"]["state"] == models.TASK_STATE_COMPLETED  # unwrapped from {"task":..}
    assert task["metadata"]["beacon"]["inbound_verified"] is True
    assert task["metadata"]["beacon"]["inbound_agent_id"] == sender.agent_id


def test_send_plain_message_and_get_task(server):
    srv, _ = server
    with A2AClient(srv.url, timeout=5) as c:
        task = c.send_message(models.make_message(models.ROLE_USER, [models.text_part("hey")]))
        assert task["metadata"]["beacon"]["inbound_verified"] is False
        assert c.get_task(task["id"])["id"] == task["id"]


def test_transport_shim(server, sender):
    srv, ident = server
    with A2ATransport(srv.url, timeout=5) as t:
        assert t.base_url == srv.url
        assert t.card()["supportedInterfaces"][0]["url"] == srv.url + "/a2a"
        out = t.send(signed(sender))
        assert out["reply_verified"] is True and out["reply_agent_id"] == ident.agent_id


# ── Error mapping ──


def test_server_errors_map_to_a2a_error_codes(server, sender):
    srv, _ = server
    with A2AClient(srv.url, timeout=5) as c:
        with pytest.raises(A2AError) as nf:
            c.get_task("does-not-exist")
        assert nf.value.code == models.ERR_TASK_NOT_FOUND

        task = c.send_message(models.make_message(models.ROLE_USER, [models.text_part("x")]))
        with pytest.raises(A2AError) as nc:
            c.cancel_task(task["id"])
        assert nc.value.code == models.ERR_TASK_NOT_CANCELABLE

        env = signed(sender)
        env["text"] = "tampered"
        with pytest.raises(A2AError) as bad:
            c.send_envelope(env)
        assert bad.value.code == models.ERR_INVALID_PARAMS
        assert bad.value.data["reason"] == "signature_invalid"

        good = signed(sender)
        c.send_envelope(good)
        with pytest.raises(A2AError) as rp:
            c.send_envelope(good)
        assert rp.value.data["reason"] == "replay_nonce"


def test_argument_validation(server):
    srv, _ = server
    with A2AClient(srv.url, timeout=5) as c:
        with pytest.raises(ValueError):
            c.get_task("")
        with pytest.raises(TypeError):
            c.send_message("not a dict")
    for bad in ("ftp://x", "", "not a url"):
        with pytest.raises(A2AError):
            A2AClient(bad)
    with pytest.raises(ValueError):
        A2AClient("http://127.0.0.1:1", timeout=0)
    with pytest.raises(ValueError):
        A2AClient("http://127.0.0.1:1", max_response_bytes=0)


def test_unreachable_host_raises_a2a_error():
    # Port 1 on loopback: nothing listens there.
    with A2AClient("http://127.0.0.1:1", timeout=2) as c:
        with pytest.raises(A2AError) as ei:
            c.get_card()
    assert ei.value.data["reason"] == "card_unavailable"


# ── Reply verification honesty ──


def test_tampered_reply_reported_invalid_not_raised(sender):
    responder = AgentIdentity.generate()

    def handler(inbound):
        reply = signed(responder, kind="a2a_ack")
        reply["text"] = "altered after signing"
        return reply

    srv, _ = _start(handler)
    try:
        with A2AClient(srv.url, timeout=5) as c:
            out = c.send_envelope(signed(sender))
    finally:
        srv.stop()
    assert out["reply_verified"] is False
    assert out["reply_signature"] == "invalid"
    assert out["reply_agent_id"] is None
    assert out["reply_claimed_agent_id"] == responder.agent_id


def test_unverifiable_reply_then_known_key(sender):
    responder = AgentIdentity.generate()
    srv, _ = _start(
        lambda inbound: signed(
            responder, include_pubkey=False, kind="a2a_ack", re=inbound["envelope"]["nonce"]
        )
    )
    try:
        with A2AClient(srv.url, timeout=5) as c:
            out = c.send_envelope(signed(sender))
            assert out["reply_signature"] == "unverifiable"
            assert out["reply_verified"] is False and out["reply_agent_id"] is None
            out2 = c.send_envelope(
                signed(sender), known_keys={responder.agent_id: responder.public_key_hex}
            )
            assert out2["reply_verified"] is True
            assert out2["reply_agent_id"] == responder.agent_id
    finally:
        srv.stop()


def test_no_reply_envelope_is_absent(sender):
    srv, _ = _start(lambda inbound: None)
    try:
        with A2AClient(srv.url, timeout=5) as c:
            out = c.send_envelope(signed(sender))
    finally:
        srv.stop()
    assert out["reply_signature"] == "absent" and out["reply_envelope"] is None


# ── SSRF guard: cross-origin RPC url ──


def test_cross_origin_rpc_url_refused_then_allowed(server, sender):
    srv, ident = server
    # Same server, but the card now advertises a different origin (localhost vs 127.0.0.1).
    srv.app.config["A2A_URL"] = f"http://localhost:{srv.port}"
    with A2AClient(srv.url, timeout=5) as c:
        with pytest.raises(A2AError) as ei:
            _ = c.rpc_url
        assert ei.value.data["reason"] == "cross_origin_rpc"
        with pytest.raises(A2AError):
            c.send_message(models.make_message(models.ROLE_USER, [models.text_part("x")]))
    with A2AClient(srv.url, timeout=5, allow_cross_origin=True) as c:
        assert c.rpc_url == f"http://localhost:{srv.port}/a2a"
        out = c.send_envelope(signed(sender))
        assert out["reply_verified"] is True


def test_cross_origin_redirect_refused_same_origin_followed():
    from flask import redirect

    holder = {}

    def setup(app):
        @app.route("/cross/.well-known/agent-card.json")
        def cross():
            return redirect(f"http://localhost:{holder['port']}/.well-known/agent-card.json", 302)

        @app.route("/same/.well-known/agent-card.json")
        def same():
            return redirect("/.well-known/agent-card.json", 302)

    srv, _ = _start(setup=setup)
    holder["port"] = srv.port
    try:
        with A2AClient(srv.url + "/cross", timeout=5) as c:
            with pytest.raises(A2AError) as ei:
                c.get_card()
            assert ei.value.data["reason"] == "cross_origin_redirect"
        with A2AClient(srv.url + "/same", timeout=5) as c:
            assert c.get_card()["supportedInterfaces"][0]["url"] == srv.url + "/a2a"
    finally:
        srv.stop()


# ── Bounded responses ──


def test_oversized_card_refused(server):
    srv, _ = server
    with A2AClient(srv.url, timeout=5, max_response_bytes=256) as c:
        with pytest.raises(A2AError) as ei:
            c.get_card()
    assert ei.value.data["reason"] == "response_too_large"


def test_oversized_rpc_response_refused(sender):
    responder = AgentIdentity.generate()
    srv, _ = _start(
        lambda inbound: signed(
            responder, kind="a2a_ack", text="x" * 200_000, re=inbound["envelope"]["nonce"]
        )
    )
    try:
        with A2AClient(srv.url, timeout=5, max_response_bytes=64 * 1024) as c:
            c.get_card()  # card itself fits
            with pytest.raises(A2AError) as ei:
                c.send_envelope(signed(sender))
        assert ei.value.data["reason"] == "response_too_large"
        # The default 1 MiB bound accepts it.
        with A2AClient(srv.url, timeout=5) as c:
            assert c.send_envelope(signed(sender))["reply_verified"] is True
    finally:
        srv.stop()


def test_wire_headers_and_message_shape(sender):
    """The request carries A2A-Version / A2A-Extensions and a lossless envelope."""
    from flask import request

    seen = {}

    def setup(app):
        @app.before_request
        def capture():
            if request.path == "/a2a":
                seen["headers"] = dict(request.headers)
                seen["body"] = request.get_json(silent=True)

    srv, _ = _start(setup=setup)
    env = signed(sender)
    try:
        with A2AClient(srv.url, timeout=5) as c:
            c.send_envelope(env)
    finally:
        srv.stop()
    assert seen["headers"]["A2A-Version"] == "1.0"
    assert models.BEACON_EXTENSION_URI in seen["headers"]["A2A-Extensions"]
    body = seen["body"]
    assert body["method"] == "SendMessage"
    assert body["params"]["configuration"] == {}
    sent_msg = body["params"]["message"]
    expected = envelope_to_message(env)
    assert sent_msg["parts"][1] == expected["parts"][1]


# ── Reply binding (red-team: echoed / captured envelopes are not replies) ──


def _fake_peer(result_fn):
    """A2AServer whose /a2a answers with ``result_fn(params)`` as the JSON-RPC result."""
    from flask import jsonify, request

    def setup(app):
        @app.before_request
        def fake():
            if request.path == "/a2a" and request.method == "POST":
                body = request.get_json()
                return jsonify(
                    {"jsonrpc": "2.0", "id": body["id"], "result": result_fn(body["params"])}
                )
            return None

    return _start(setup=setup)


def _task_with(status_msg, history=None, artifacts=None):
    task = models.make_task(state="completed", message=status_msg, history=history, artifacts=artifacts)
    return {"task": task}


def test_echoed_request_in_history_is_not_a_verified_reply(sender):
    """Peer echoes our signed request in history; status message has no envelope."""
    srv, _ = _fake_peer(
        lambda params: _task_with(
            models.make_message(models.ROLE_AGENT, [models.text_part("ok")]),
            history=[params["message"]],
        )
    )
    try:
        with A2AClient(srv.url, timeout=5) as c:
            out = c.send_envelope(signed(sender))
    finally:
        srv.stop()
    assert out["reply_signature"] == "absent"
    assert out["reply_verified"] is False and out["reply_agent_id"] is None


def test_echoed_request_as_status_message_is_unbound(sender):
    """Peer reflects our own signed envelope back as its agent-role status message."""
    def result(params):
        msg = dict(params["message"])
        msg["role"] = models.ROLE_AGENT
        return _task_with(msg)

    srv, _ = _fake_peer(result)
    try:
        with A2AClient(srv.url, timeout=5) as c:
            out = c.send_envelope(signed(sender))
    finally:
        srv.stop()
    assert out["reply_verified"] is False
    assert out["reply_signature"] == "unbound"
    assert out["reply_unbound_reason"] == "reply_is_request_echo"
    assert out["reply_agent_id"] is None


def test_user_role_status_message_is_not_a_reply(sender):
    responder = AgentIdentity.generate()

    def result(params):
        nonce = params["message"]["metadata"]["beacon"]["nonce"]
        return _task_with(envelope_to_message(signed(responder, kind="a2a_ack", re=nonce)))

    srv, _ = _fake_peer(result)
    try:
        with A2AClient(srv.url, timeout=5) as c:
            out = c.send_envelope(signed(sender))
    finally:
        srv.stop()
    assert out["reply_signature"] == "absent" and out["reply_verified"] is False


def test_captured_third_party_envelope_is_unbound(sender):
    """A valid envelope from X that does not answer our nonce is not 'a verified reply from X'."""
    victim = AgentIdentity.generate()
    captured = signed(victim, kind="a2a_ack", re="some-other-nonce")
    srv, _ = _fake_peer(
        lambda params: _task_with(envelope_to_message(captured, role=models.ROLE_AGENT))
    )
    try:
        with A2AClient(srv.url, timeout=5) as c:
            out = c.send_envelope(signed(sender))
    finally:
        srv.stop()
    assert out["reply_verified"] is False
    assert out["reply_signature"] == "unbound"
    assert out["reply_unbound_reason"] == "reply_re_mismatch"
    assert out["reply_agent_id"] is None
    assert out["reply_claimed_agent_id"] == victim.agent_id


def test_stale_bound_reply_is_unbound(sender):
    responder = AgentIdentity.generate()

    def result(params):
        nonce = params["message"]["metadata"]["beacon"]["nonce"]
        old = signed(responder, kind="a2a_ack", re=nonce, ts=int(time.time()) - 3600)
        return _task_with(envelope_to_message(old, role=models.ROLE_AGENT))

    srv, _ = _fake_peer(result)
    try:
        with A2AClient(srv.url, timeout=5) as c:
            out = c.send_envelope(signed(sender))
    finally:
        srv.stop()
    assert out["reply_signature"] == "unbound"
    assert out["reply_unbound_reason"] == "reply_stale_ts"


# ── Red-team: overall deadline holds against a slow-drip server ──


def test_slow_drip_body_hits_overall_deadline():
    import socket
    import threading

    lsock = socket.socket()
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(1)
    port = lsock.getsockname()[1]
    stop = threading.Event()

    def drip():
        conn, _ = lsock.accept()
        try:
            conn.recv(65536)
            conn.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 200\r\n\r\n"
            )
            # One byte every 0.2 s: each recv() completes well inside the
            # 1 s socket timeout, so only the overall deadline can stop it.
            for _ in range(200):
                if stop.is_set():
                    break
                conn.sendall(b" ")
                time.sleep(0.2)
        except OSError:
            pass
        finally:
            conn.close()

    t = threading.Thread(target=drip, daemon=True)
    t.start()
    try:
        with A2AClient(f"http://127.0.0.1:{port}", timeout=1.0) as c:
            start = time.monotonic()
            with pytest.raises(A2AError) as ei:
                c._request("GET", f"http://127.0.0.1:{port}/.well-known/agent-card.json")
            elapsed = time.monotonic() - start
    finally:
        stop.set()
        lsock.close()
        t.join(timeout=5)
    assert ei.value.data["reason"] == "timeout"
    assert elapsed < 2.5, elapsed
