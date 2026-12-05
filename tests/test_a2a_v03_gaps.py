# SPDX-License-Identifier: MIT
"""A2A v0.3 gaps closed in round 2.

(a) ``validate_a2a_card`` accepts a legitimate v0.3 card (top-level ``url``,
    no ``supportedInterfaces``) and checks it against the v0.3 required fields;
    the 1.0 rules are unchanged. Loop peer mode reports ``card_valid`` for a v0.3 peer.
(b) A Beacon-signed envelope sent in the v0.3 message shape (``kind``
    discriminators, lowercase role, ``message/send``) to the Beacon A2A server
    is verified and answered with a signed reply in the v0.3 shape: via the
    Flask test client, and via the official a2a-sdk client's v0.3 transport.
(c) ``GetTask`` / ``CancelTask`` against the Beacon-aware a2a-sdk server
    (``SDKPeer("beacon")``), 1.0 and v0.3-compat.
(d) Property-style robustness: seeded random mutations of valid requests
    never produce a 500, a traceback, an internal error, or a malformed
    JSON-RPC response.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import random
import time

import pytest

from beacon_skill import codec, storage
from beacon_skill.a2a import models
from beacon_skill.a2a.card import generate_a2a_card, validate_a2a_card
from beacon_skill.a2a.mapping import (
    envelope_to_message,
    extract_reply_envelope,
    message_to_inbound,
)
from beacon_skill.a2a.server import A2AServer, create_a2a_app
from beacon_skill.guard import clear_nonce_cache
from beacon_skill.identity import AgentIdentity

RPC = "/a2a"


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
    payload = {"kind": "hello", "text": "hi over a2a v0.3", "ts": int(time.time())}
    payload.update(extra)
    wire = codec.encode_envelope(payload, version=2, identity=identity, include_pubkey=True)
    return json.loads(wire.split("\n", 1)[1])


def _to_v03_message(msg):
    """1.0 Message -> v0.3 wire shape (``kind`` everywhere, lowercase role)."""
    out = {k: v for k, v in msg.items() if k not in ("role", "parts")}
    out["kind"] = "message"
    out["role"] = "user" if msg["role"] == models.ROLE_USER else "agent"
    parts = []
    for p in msg["parts"]:
        if "text" in p:
            parts.append({"kind": "text", "text": p["text"]})
        elif "data" in p:
            q = {"kind": "data", "data": p["data"]}
            if "mediaType" in p:
                q["metadata"] = {"mediaType": p["mediaType"]}
            parts.append(q)
    out["parts"] = parts
    return out


def _v03_card(url="http://127.0.0.1:9/rpc", **extra):
    card = {
        "name": "v03-agent",
        "description": "A2A v0.3 agent",
        "url": url,
        "preferredTransport": "JSONRPC",
        "protocolVersion": "0.3.0",
        "version": "0.0.1",
        "capabilities": {"streaming": False, "stateTransitionHistory": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [{"id": "echo", "name": "Echo", "description": "echo", "tags": ["echo"]}],
    }
    card.update(extra)
    return card


# ── (a) protocol-aware card validation ──


def test_v03_card_is_valid():
    assert validate_a2a_card(_v03_card()) == []


def test_v03_card_minimal_and_with_additional_interfaces():
    minimal = _v03_card()
    for k in ("preferredTransport", "protocolVersion"):
        del minimal[k]  # both optional in v0.3 (defaults JSONRPC / 0.3.0)
    assert validate_a2a_card(minimal) == []
    extra = _v03_card(additionalInterfaces=[
        {"url": "http://127.0.0.1:9/rest", "transport": "HTTP+JSON"},
        {"url": "http://127.0.0.1:9/rpc", "transport": "JSONRPC"},
    ], supportsAuthenticatedExtendedCard=False)
    assert validate_a2a_card(extra) == []


@pytest.mark.parametrize("mutate, needle", [
    (lambda c: c.pop("url"), "'url'"),
    (lambda c: c.pop("skills"), "'skills'"),
    (lambda c: c.pop("capabilities"), "'capabilities'"),
    (lambda c: c.update(url="ftp://x/rpc"), "absolute http(s)"),
    (lambda c: c.update(url=7), "'url'"),
    (lambda c: c.update(preferredTransport="SOAP"), "preferredTransport"),
    (lambda c: c.update(protocolVersion="1.0"), "supportedInterfaces"),
    (lambda c: c.update(protocolVersion="zero"), "protocolVersion"),
    (lambda c: c.update(additionalInterfaces={"url": "x"}), "additionalInterfaces"),
    (lambda c: c.update(additionalInterfaces=[{"url": "http://h/x"}]), "transport"),
    (lambda c: c.update(additionalInterfaces=[{"url": "nope", "transport": "GRPC"}]), "url"),
    (lambda c: c.update(supportsAuthenticatedExtendedCard="yes"), "supportsAuthenticatedExtendedCard"),
    (lambda c: c["capabilities"].update(stateTransitionHistory="no"), "stateTransitionHistory"),
    (lambda c: c.update(name=""), "'name'"),
    (lambda c: c["skills"][0].pop("tags"), "tags"),
])
def test_v03_card_problems(mutate, needle):
    card = _v03_card()
    mutate(card)
    problems = validate_a2a_card(card)
    assert problems, "expected a problem for %r" % (card,)
    assert any(needle in p for p in problems), problems


def test_v1_rules_unchanged():
    ident = AgentIdentity.generate()
    ours = generate_a2a_card(ident, url="http://127.0.0.1:8080")
    # Our card carries legacy top-level url + protocolVersion too, but
    # supportedInterfaces makes it a 1.0 card judged by the 1.0 rules.
    assert "url" in ours and "supportedInterfaces" in ours
    assert validate_a2a_card(ours) == []
    broken = copy.deepcopy(ours)
    broken["supportedInterfaces"] = []
    assert any("supportedInterfaces" in p for p in validate_a2a_card(broken))
    # No url, no supportedInterfaces, no 0.x version: still a (broken) 1.0 card.
    bare = {k: v for k, v in ours.items() if k not in ("supportedInterfaces", "url",
                                                       "preferredTransport", "protocolVersion")}
    assert validate_a2a_card(bare) == ["missing required field 'supportedInterfaces'"]
    # 1.0 rules still reject a v0.3-only capability type error the same way.
    bad_caps = copy.deepcopy(ours)
    bad_caps["capabilities"]["streaming"] = "yes"
    assert any("streaming" in p for p in validate_a2a_card(bad_caps))


def test_v03_validation_agrees_with_sdk_v03_model():
    """Cross-check against the official SDK's v0.3 pydantic AgentCard."""
    v03 = pytest.importorskip("a2a.compat.v0_3.types")
    from a2a.client.card_resolver import parse_agent_card

    good = _v03_card()
    assert validate_a2a_card(good) == []
    v03.AgentCard.model_validate(good)
    proto = parse_agent_card(copy.deepcopy(good))
    assert proto.supported_interfaces[0].url == good["url"]
    assert proto.supported_interfaces[0].protocol_version == "0.3.0"
    for field in ("url", "name", "skills", "capabilities", "version",
                  "defaultInputModes", "defaultOutputModes", "description"):
        bad = copy.deepcopy(good)
        del bad[field]
        assert validate_a2a_card(bad), field
        with pytest.raises(Exception):
            v03.AgentCard.model_validate(bad)


class _V03CardPeer:
    """Tiny v0.3-only peer: legacy card path, ``message/send`` with a bare Task."""

    def __init__(self):
        from flask import Flask, jsonify, request
        from werkzeug.serving import make_server

        app = Flask(__name__)
        self.url = None

        @app.get("/.well-known/agent.json")
        def card():
            return jsonify(_v03_card(url=self.url + "/rpc"))

        @app.post("/rpc")
        def rpc():
            req = request.get_json()
            if req.get("method") != "message/send":
                return jsonify({"jsonrpc": "2.0", "id": req.get("id"),
                                "error": {"code": -32601, "message": "method not found"}})
            msg = req["params"]["message"]
            return jsonify({"jsonrpc": "2.0", "id": req.get("id"), "result": {
                "kind": "task", "id": "t1", "contextId": msg.get("contextId") or "c1",
                "status": {"state": "completed", "message": {
                    "kind": "message", "messageId": "m-r", "role": "agent",
                    "parts": [{"kind": "text", "text": "ok"}]}}}})

        self._srv = make_server("127.0.0.1", 0, app, threaded=True)
        self.url = "http://127.0.0.1:%d" % self._srv.server_port
        import threading

        self._t = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._srv.shutdown()
        self._t.join(5)


def test_loop_peer_mode_card_valid_for_v03_peer():
    from beacon_skill.a2a.loop import run_interop_loop

    with _V03CardPeer() as peer:
        report = run_interop_loop(peer_url=peer.url, timeout=10.0)
    checks = {c["name"]: c for c in report["checks"]}
    assert checks["card_fetch"]["ok"] is True, checks["card_fetch"]
    assert checks["card_valid"]["ok"] is True, checks["card_valid"]
    assert checks["plain_message"]["ok"] is True, checks["plain_message"]


# ── (b) Beacon-signed envelope in the v0.3 message shape → Beacon server ──


@pytest.fixture
def app_b():
    ident = AgentIdentity.generate()
    app = create_a2a_app(ident, url="http://beacon.test", store_inbox=True)
    return app, ident


def _rpc(client, method, params, req_id=1, version="0.3"):
    headers = {models.A2A_VERSION_HEADER: version} if version is not None else {}
    resp = client.post(RPC, json={"jsonrpc": "2.0", "id": req_id, "method": method,
                                  "params": params}, headers=headers)
    assert resp.status_code == 200
    return resp.get_json()


def test_v03_signed_envelope_verified_and_answered(app_b, beacon_dir):
    app, ident_b = app_b
    ident_a = AgentIdentity.generate()
    env = _signed(ident_a)
    msg = _to_v03_message(envelope_to_message(env, context_id="ctx-v03"))
    assert msg["kind"] == "message" and all("kind" in p for p in msg["parts"])

    c = app.test_client()
    body = _rpc(c, "message/send", {"message": msg})
    assert "error" not in body, body
    task = body["result"]
    # Answered in the v0.3 shape, because the v0.3 method name was called.
    assert task["kind"] == "task"
    assert task["status"]["state"] == "completed"
    assert task["contextId"] == "ctx-v03"
    status_msg = task["status"]["message"]
    assert status_msg["kind"] == "message" and status_msg["role"] == "agent"
    assert all("kind" in p for p in status_msg["parts"])

    meta = task["metadata"]["beacon"]
    assert meta["inbound_verified"] is True
    assert meta["inbound_agent_id"] == ident_a.agent_id
    assert meta["re"] == env["nonce"]

    reply = extract_reply_envelope(task)
    assert reply is not None
    assert codec.verify_envelope(reply) is True
    assert reply["agent_id"] == ident_b.agent_id
    assert reply["re"] == env["nonce"]
    back = message_to_inbound(status_msg)
    assert back["verified"] is True and back["agent_id"] == ident_b.agent_id

    rec = [json.loads(line) for line in (beacon_dir / "inbox.jsonl").read_text().splitlines()]
    assert rec[-1]["verified"] is True and rec[-1]["platform"] == "a2a"

    got = _rpc(c, "tasks/get", {"id": task["id"]}, req_id=2)["result"]
    assert got["kind"] == "task" and got["id"] == task["id"]
    assert extract_reply_envelope(got) == reply
    err = _rpc(c, "tasks/cancel", {"id": task["id"]}, req_id=3)["error"]
    assert err["code"] == models.ERR_TASK_NOT_CANCELABLE


@pytest.mark.parametrize("version", ["0.3", None, ""])
def test_v03_signed_envelope_any_v03_version_header(app_b, version):
    app, _ = app_b
    env = _signed(AgentIdentity.generate())
    body = _rpc(app.test_client(), "message/send",
                {"message": _to_v03_message(envelope_to_message(env))}, version=version)
    assert body["result"]["metadata"]["beacon"]["inbound_verified"] is True


def test_v03_tampered_and_replayed_rejected(app_b):
    app, _ = app_b
    c = app.test_client()
    ident_a = AgentIdentity.generate()

    env = _signed(ident_a)
    tampered = copy.deepcopy(env)
    tampered["text"] = "evil"
    err = _rpc(c, "message/send", {"message": _to_v03_message(envelope_to_message(tampered))})["error"]
    assert err["code"] == models.ERR_INVALID_PARAMS
    assert err["data"]["reason"] == "signature_invalid"

    fresh = _signed(ident_a)
    first = _rpc(c, "message/send", {"message": _to_v03_message(envelope_to_message(fresh))})
    assert first["result"]["metadata"]["beacon"]["inbound_verified"] is True
    again = _rpc(c, "message/send", {"message": _to_v03_message(envelope_to_message(fresh))}, req_id=2)
    assert again["error"]["code"] == models.ERR_INVALID_PARAMS
    assert "replay" in again["error"]["data"]["reason"]


def test_v03_plain_message_unverified_never_signed_for(app_b):
    app, ident_b = app_b
    msg = {"kind": "message", "messageId": "plain-v03", "role": "user",
           "parts": [{"kind": "text", "text": "hello, no envelope"}]}
    task = _rpc(app.test_client(), "message/send", {"message": msg})["result"]
    meta = task["metadata"]["beacon"]
    assert meta["inbound_verified"] is False and meta["inbound_agent_id"] is None
    assert meta["re"] == "plain-v03"
    # The default handler still acks with B's own signed envelope; it never
    # claims to be the sender.
    reply = extract_reply_envelope(task)
    if reply is not None:
        assert reply["agent_id"] == ident_b.agent_id


def test_sdk_v03_client_signed_envelope_to_beacon_server():
    """The official a2a-sdk client, forced onto its v0.3 transport by the card."""
    pytest.importorskip("a2a.client")
    httpx = pytest.importorskip("httpx")
    json_format = pytest.importorskip("google.protobuf.json_format")
    from a2a.client import ClientConfig, ClientFactory
    from a2a.types import AgentCard, CancelTaskRequest, GetTaskRequest, Message, SendMessageRequest

    ident_b = AgentIdentity.generate()
    ident_a = AgentIdentity.generate()
    env = _signed(ident_a)
    srv = A2AServer(ident_b, store_inbox=False)
    srv.start()
    try:
        card = generate_a2a_card(ident_b, url=srv.url)
        for iface in card["supportedInterfaces"]:
            iface["protocolVersion"] = models.LEGACY_PROTOCOL_VERSION
        card_proto = json_format.ParseDict(card, AgentCard(), ignore_unknown_fields=True)
        proto_msg = json_format.ParseDict(envelope_to_message(env), Message())
        wire = []

        async def _record(request):
            wire.append((dict(request.headers), json.loads(request.content or b"{}")))

        async def go():
            hx = httpx.AsyncClient(event_hooks={"request": [_record]}, timeout=10)
            client = ClientFactory(ClientConfig(streaming=False, httpx_client=hx)).create(card_proto)
            try:
                events = [json_format.MessageToDict(ev)
                          async for ev in client.send_message(SendMessageRequest(message=proto_msg))]
                tid = events[0]["task"]["id"]
                got = json_format.MessageToDict(await client.get_task(GetTaskRequest(id=tid)))
                cancel_err = None
                try:
                    await client.cancel_task(CancelTaskRequest(id=tid))
                except Exception as exc:
                    cancel_err = exc
                return events, got, cancel_err
            finally:
                await client.close()
                await hx.aclose()

        events, got, cancel_err = asyncio.run(asyncio.wait_for(go(), 30))
    finally:
        srv.stop()

    # It really spoke v0.3 on the wire.
    headers, first = wire[0]
    assert first["method"] == "message/send"
    assert first["params"]["message"]["kind"] == "message"
    assert all("kind" in p for p in first["params"]["message"]["parts"])
    assert {k.lower(): v for k, v in headers.items()}.get("a2a-version", "0.3").startswith("0")
    assert [w[1]["method"] for w in wire[1:]] == ["tasks/get", "tasks/cancel"]

    task = events[0]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    meta = task["metadata"]["beacon"]
    assert meta["inbound_verified"] is True  # after the protobuf hop (ints -> floats)
    assert meta["inbound_agent_id"] == ident_a.agent_id
    assert meta["re"] == env["nonce"]
    back = message_to_inbound(task["status"]["message"])
    assert back["verified"] is True and back["agent_id"] == ident_b.agent_id
    assert back["envelope"]["re"] == env["nonce"]
    assert got["id"] == task["id"]
    assert cancel_err is not None


# ── (c) GetTask / CancelTask against the Beacon-aware a2a-sdk server ──


@pytest.fixture(params=[False, True], ids=["v1.0", "v0.3-compat"])
def beacon_peer(request):
    pytest.importorskip("a2a.server.routes")
    pytest.importorskip("starlette")
    pytest.importorskip("uvicorn")
    from beacon_skill.a2a.sdk_peer import SDKPeer

    with SDKPeer("beacon", v03=request.param) as peer:
        yield peer


def test_get_and_cancel_against_beacon_sdk_peer(beacon_peer):
    from beacon_skill.a2a.client import A2AClient, A2AError
    from beacon_skill.a2a.sdk_peer import HOLD_TEXT

    ident_a = AgentIdentity.generate()
    with A2AClient(beacon_peer.url, timeout=10) as c:
        assert c.legacy is beacon_peer.v03
        out = c.send_envelope(_signed(ident_a))
        assert out["reply_verified"] is True
        task = out["result"]
        assert task["status"]["state"] == models.TASK_STATE_COMPLETED

        got = c.get_task(task["id"])
        assert got["id"] == task["id"]
        assert got["status"]["state"] == models.TASK_STATE_COMPLETED
        # The signed reply is still in the stored task and still verifies.
        stored_reply = message_to_inbound(got["status"]["message"])
        assert stored_reply["verified"] is True
        assert stored_reply["agent_id"] == beacon_peer.identity.agent_id

        with pytest.raises(A2AError) as terminal:
            c.cancel_task(task["id"])
        assert terminal.value.code == models.ERR_TASK_NOT_CANCELABLE
        with pytest.raises(A2AError) as missing:
            c.get_task("no-such-task")
        assert missing.value.code == models.ERR_TASK_NOT_FOUND
        with pytest.raises(A2AError) as missing_cancel:
            c.cancel_task("no-such-task")
        assert missing_cancel.value.code == models.ERR_TASK_NOT_FOUND

        # A verified sender parks a task; it is cancelable and nothing is signed.
        held = c.send_envelope(_signed(ident_a, text=HOLD_TEXT))
        assert held["reply_envelope"] is None and held["reply_verified"] is False
        held_task = held["result"]
        assert held_task["status"]["state"] == models.TASK_STATE_INPUT_REQUIRED
        assert c.get_task(held_task["id"])["status"]["state"] == models.TASK_STATE_INPUT_REQUIRED
        canceled = c.cancel_task(held_task["id"])
        assert canceled["status"]["state"] == models.TASK_STATE_CANCELED
        assert c.get_task(held_task["id"])["status"]["state"] == models.TASK_STATE_CANCELED
        with pytest.raises(A2AError) as again:
            c.cancel_task(held_task["id"])
        assert again.value.code == models.ERR_TASK_NOT_CANCELABLE

        # A plain (unsigned) sender can park one too.
        plain = c.send_message(models.make_message(models.ROLE_USER, [models.text_part(HOLD_TEXT)]))
        assert plain["status"]["state"] == models.TASK_STATE_INPUT_REQUIRED
        assert extract_reply_envelope(plain) is None
        assert c.cancel_task(plain["id"])["status"]["state"] == models.TASK_STATE_CANCELED


# ── (d) property-style robustness ──

_JUNK = [None, True, 0, -1, 2 ** 64, 1.5, float("1e308"), "", "x", [], {}, ["a"], {"a": 1}]


def _paths(obj, prefix=()):
    """All container paths (to dicts / lists) inside obj, including the root."""
    yield prefix, obj
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                yield from _paths(v, prefix + (k,))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            if isinstance(v, (dict, list)):
                yield from _paths(v, prefix + (i,))


def _nest(value, depth, rng):
    for _ in range(depth):
        value = [value] if rng.random() < 0.5 else {"n": value}
    return value


def _mutate(req, rng, budget):
    """Apply one random structural mutation to a deep copy of req.

    Nesting stays shallow here (copy.deepcopy recurses); nesting deeper than
    the recursion limit is covered by test_fuzz_deep_nesting_inside_body_cap.
    """
    req = copy.deepcopy(req)
    containers = [(p, c) for p, c in _paths(req) if c]
    path, target = rng.choice(containers)
    keys = list(target.keys()) if isinstance(target, dict) else list(range(len(target)))
    key = rng.choice(keys)
    op = rng.choice(["drop", "rename", "junk", "junk", "nest", "huge", "dup", "kind", "swap_type"])
    if op == "drop":
        del target[key]
    elif op == "rename" and isinstance(target, dict):
        target[str(key) + rng.choice(["_", "X", "\u0000", "é"])] = target.pop(key)
    elif op == "junk":
        target[key] = rng.choice(_JUNK)
    elif op == "nest":
        target[key] = _nest(target[key], rng.choice([2, 20, 100]), rng)
    elif op == "huge":
        target[key] = rng.choice(["A", "é", "\U0001f600", "<>\"'\\"]) * rng.randint(1, budget)
    elif op == "dup" and isinstance(target, list):
        target.extend([copy.deepcopy(target[key])] * rng.choice([1, 31, 40]))
    elif op == "kind" and isinstance(target, dict):
        target["kind"] = rng.choice(["text", "data", "file", "task", "message", "bogus", 3])
    else:  # swap_type
        v = target[key]
        target[key] = json.dumps(v) if not isinstance(v, str) else {"s": v}
    return req


def _sse_events(text):
    """(event, data) pairs of an SSE body (the server writes LF or CRLF framing)."""
    out = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        name, data = "message", []
        for line in block.split("\n"):
            if line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            value = value[1:] if value.startswith(" ") else value
            if field == "event":
                name = value
            elif field == "data":
                data.append(value)
        out.append((name, "\n".join(data)))
    return out


def _assert_well_formed_stream(resp, text, req_id=None):
    """An SSE answer: every event a JSON-RPC result with one id, ending in a Task."""
    assert resp.status_code == 200, resp.status_code
    events = _sse_events(text)
    assert events, text[:200]
    ids = set()
    final = None
    for name, data in events:
        assert name == "message", name
        body = json.loads(data)
        assert body.get("jsonrpc") == "2.0" and "result" in body and "error" not in body, body
        ids.add(json.dumps(body.get("id")))
        result = body["result"]
        assert isinstance(result, dict), body
        if result.get("kind"):  # v0.3 message/stream: a bare object with a kind
            assert result["kind"] in ("task", "status-update"), result
            final = result if result["kind"] == "task" else None
        else:  # 1.0: exactly one StreamResponse member
            assert len([k for k in models.STREAM_RESULT_KEYS if k in result]) == 1, result
            final = result.get("task")
    assert len(ids) == 1, ids
    if req_id is not None:
        assert ids == {json.dumps(req_id)}, (ids, req_id)
    assert isinstance(final, dict), "stream must end with a Task"
    assert isinstance(final.get("id"), str) and isinstance(final.get("status"), dict), final
    return {"jsonrpc": "2.0", "id": json.loads(ids.pop()), "result": final, "stream": True}


def _assert_well_formed(resp, allow_internal=False, req_id=None):
    """No 500, no traceback, one JSON-RPC 2.0 object with exactly one of result/error.

    A successful streaming send is an SSE body instead; it is checked event by
    event (``_assert_well_formed_stream``) and returned as ``{"result": <final Task>}``.
    """
    assert resp.status_code in (200, 413), resp.status_code
    text = resp.get_data(as_text=True)
    assert "Traceback" not in text and 'File "' not in text
    if (resp.content_type or "").startswith(models.SSE_MEDIA_TYPE):
        return _assert_well_formed_stream(resp, text, req_id)
    body = json.loads(text)
    assert isinstance(body, dict) and body.get("jsonrpc") == "2.0", body
    assert ("result" in body) != ("error" in body), body
    if "error" in body:
        err = body["error"]
        assert isinstance(err.get("code"), int) and isinstance(err.get("message"), str), err
        # -32603 means an unexpected exception escaped into the generic handler.
        if not allow_internal:
            assert err["code"] != models.ERR_INTERNAL, body
        return body
    result = body["result"]
    assert isinstance(result, dict), body
    task = result.get("task", result)
    assert isinstance(task.get("id"), str) and isinstance(task.get("status"), dict), body
    return body


def _seed_requests(ident_a):
    """Fresh seeds; called once per fuzz iteration so every signed envelope is
    new (the replay guard would otherwise reject every copy after the first
    and the verified path would barely be reached)."""
    env1 = _signed(ident_a)
    env2 = _signed(ident_a)
    env3 = _signed(ident_a)
    env4 = _signed(ident_a)
    plain = models.make_message(models.ROLE_USER, [models.text_part("plain")], context_id="c")
    return [
        {"jsonrpc": "2.0", "id": 6, "method": models.METHOD_SEND_STREAMING,
         "params": {"message": envelope_to_message(env3), "configuration": {}}},
        {"jsonrpc": "2.0", "id": "st", "method": "message/stream",
         "params": {"message": _to_v03_message(envelope_to_message(env4))}},
        {"jsonrpc": "2.0", "id": 7, "method": models.METHOD_SEND_STREAMING,
         "params": {"message": plain}},
        {"jsonrpc": "2.0", "id": 1, "method": models.METHOD_SEND,
         "params": {"message": envelope_to_message(env1), "configuration": {}}},
        {"jsonrpc": "2.0", "id": "s", "method": "message/send",
         "params": {"message": _to_v03_message(envelope_to_message(env2))}},
        {"jsonrpc": "2.0", "id": 2, "method": models.METHOD_SEND, "params": {"message": plain}},
        {"jsonrpc": "2.0", "id": 3, "method": "message/send",
         "params": {"message": _to_v03_message(plain)}},
        {"jsonrpc": "2.0", "id": 4, "method": models.METHOD_GET_TASK, "params": {"id": "x"}},
        {"jsonrpc": "2.0", "id": 5, "method": "tasks/cancel", "params": {"id": "x"}},
    ]


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_fuzz_mutated_requests_never_crash(seed, caplog):
    rng = random.Random(seed)
    ident_b = AgentIdentity.generate()
    max_body = 64 * 1024
    # Vary the stream event bound so truncation (final Task always kept) is fuzzed too.
    app = create_a2a_app(ident_b, url="http://beacon.test", store_inbox=True, max_body=max_body,
                         max_stream_events={1: 1, 2: 2, 3: 3, 4: 16}[seed])
    c = app.test_client()
    ident_a = AgentIdentity.generate()
    caplog.set_level(logging.ERROR, logger="beacon_skill")
    results = {"result": 0, "error": 0, "too_large": 0, "stream": 0, "verified": 0}
    for _ in range(150):
        req = rng.choice(_seed_requests(ident_a))
        for _ in range(rng.choice([1, 1, 2, 3])):
            req = _mutate(req, rng, budget=max_body // 2)
        try:
            raw = json.dumps(req)
        except (ValueError, RecursionError):
            continue
        req_id = req.get("id") if isinstance(req, dict) else None
        if rng.random() < 0.05:
            raw = raw[: rng.randint(0, len(raw))]  # truncated JSON
            req_id = None
        resp = c.post(RPC, data=raw.encode("utf-8", "surrogatepass"),
                      content_type="application/json",
                      headers={models.A2A_VERSION_HEADER: rng.choice(["1.0", "0.3", ""])})
        if resp.status_code == 413:
            results["too_large"] += 1
        body = _assert_well_formed(resp, req_id=req_id if isinstance(req_id, (str, int)) else None)
        results["result" if "result" in body else "error"] += 1
        if body.get("stream"):
            results["stream"] += 1
        meta = body.get("result", {}).get("metadata") if isinstance(body.get("result"), dict) else None
        if isinstance(meta, dict) and (meta.get("beacon") or {}).get("inbound_verified") is True:
            results["verified"] += 1
    # The corpus must exercise both outcomes, not just bounce off validation,
    # and must reach the streaming renderer and the verified-envelope path.
    assert results["result"] > 0 and results["error"] > 0, results
    assert results["stream"] > 0 and results["verified"] > 0, results
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors, [r.getMessage() for r in errors]


def _send_raw(message_json):
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                       "params": {"message": "@@"}}).replace('"@@"', message_json)


@pytest.mark.parametrize("depth", [65, 900, 3000])
@pytest.mark.parametrize("signed", [False, True], ids=["unsigned", "signed"])
def test_deeply_nested_envelope_is_invalid_params(depth, signed, caplog):
    """Nesting inside beacon_envelope past MAX_ENVELOPE_DEPTH: clean -32602, no crash."""
    from beacon_skill.a2a.mapping import MAX_ENVELOPE_DEPTH

    app = create_a2a_app(AgentIdentity.generate(), url="http://beacon.test", store_inbox=True)
    c = app.test_client()
    caplog.set_level(logging.ERROR, logger="beacon_skill")
    if signed:
        env = _signed(AgentIdentity.generate())
    else:
        env = {"kind": "hello", "agent_id": "bcn_unsigned", "nonce": "n-%d" % depth}
    env["x"] = "@@"
    deep = '{"a":' * depth + "1.0" + "}" * depth
    msg_json = json.dumps(envelope_to_message(env)).replace('"@@"', deep)
    assert depth + 1 > MAX_ENVELOPE_DEPTH
    raw = _send_raw(msg_json)
    # Older interpreters (CPython 3.9's json scanner) hit RecursionError
    # parsing very deep bodies; the server then rejects at the parse layer.
    # Either way it must be a clean JSON-RPC error with nothing logged.
    try:
        json.loads(raw)
        parses = True
    except RecursionError:
        parses = False
    body = _assert_well_formed(c.post(RPC, data=raw, content_type="application/json"))
    if parses:
        assert body["error"]["code"] == models.ERR_INVALID_PARAMS, body
        assert body["error"]["data"]["reason"] == "invalid_envelope"
    else:
        assert body["error"]["code"] == models.ERR_PARSE, body
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors, [r.getMessage() for r in errors]


def test_envelope_nesting_within_limit_is_accepted():
    from beacon_skill.a2a.mapping import MAX_ENVELOPE_DEPTH

    app = create_a2a_app(AgentIdentity.generate(), url="http://beacon.test", store_inbox=False)
    env = {"kind": "hello", "agent_id": "bcn_unsigned", "nonce": "n-ok", "x": "@@"}
    inner = MAX_ENVELOPE_DEPTH - 1  # the envelope itself is level 1
    deep = '{"a":' * inner + "1" + "}" * inner
    msg_json = json.dumps(envelope_to_message(env)).replace('"@@"', deep)
    body = _assert_well_formed(app.test_client().post(
        RPC, data=_send_raw(msg_json), content_type="application/json"))
    assert body["result"]["task"]["metadata"]["beacon"]["inbound_verified"] is False


_PARSE_DEPTH = 40_000  # deeper than json.loads can recurse, still < 256 KiB


def _parse_level_bombs():
    deep_list = "[" * _PARSE_DEPTH + "]" * _PARSE_DEPTH
    deep_obj = '{"a":' * _PARSE_DEPTH + "1" + "}" * _PARSE_DEPTH
    msg = models.make_message(models.ROLE_USER, [models.text_part("x")])
    return [
        deep_list,
        deep_obj,
        _send_raw(deep_obj),
        _send_raw(json.dumps(dict(msg, metadata="@@")).replace('"@@"', deep_obj)),
        _send_raw(json.dumps(dict(msg, parts=[{"data": "@@"}])).replace('"@@"', deep_obj)),
    ]


def test_parse_level_deep_nesting_minimum_contract():
    """Bodies json.loads cannot parse (RecursionError): still no 500, no traceback."""
    app = create_a2a_app(AgentIdentity.generate(), url="http://beacon.test", store_inbox=False)
    c = app.test_client()
    for raw in _parse_level_bombs():
        assert len(raw) < 262144
        body = _assert_well_formed(c.post(RPC, data=raw, content_type="application/json"),
                                   allow_internal=True)
        assert "error" in body


def test_parse_level_deep_nesting_is_parse_error(caplog):
    app = create_a2a_app(AgentIdentity.generate(), url="http://beacon.test", store_inbox=False)
    c = app.test_client()
    caplog.set_level(logging.ERROR, logger="beacon_skill")
    for raw in _parse_level_bombs():
        body = _assert_well_formed(c.post(RPC, data=raw, content_type="application/json"))
        assert body["error"]["code"] in (models.ERR_PARSE, models.ERR_INVALID_REQUEST), body
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors, [r.getMessage() for r in errors]


def test_fuzz_huge_strings_within_cap():
    ident_b = AgentIdentity.generate()
    app = create_a2a_app(ident_b, url="http://beacon.test", store_inbox=True)
    c = app.test_client()
    rng = random.Random(7)
    for size in (1, 1000, 100_000, 250_000):
        s = "".join(rng.choice("abcé\U0001f600\"\\<") for _ in range(16)) * (size // 16 + 1)
        s = s[:size]
        for msg in (
            models.make_message(models.ROLE_USER, [models.text_part(s)]),
            models.make_message(models.ROLE_USER, [models.data_part({"k": s})], metadata={"m": s}),
            {"kind": "message", "messageId": "m", "role": "user", "parts": [{"kind": "text", "text": s}]},
        ):
            raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "message/send",
                              "params": {"message": msg}})
            _assert_well_formed(c.post(RPC, data=raw, content_type="application/json"))
