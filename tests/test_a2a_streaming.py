# SPDX-License-Identifier: MIT
"""A2A streaming: SendStreamingMessage / message/stream over SSE (server + client)."""

from __future__ import annotations

import json
import socket
import threading
import time

import pytest

from beacon_skill import codec, storage
from beacon_skill.a2a import models
from beacon_skill.a2a.client import A2AClient, A2AError, _deadline_session
from beacon_skill.a2a.mapping import extract_envelope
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


def signed(identity, **extra):
    payload = {"kind": "hello", "text": "hi", "ts": int(time.time())}
    payload.update(extra)
    wire = codec.encode_envelope(payload, version=2, identity=identity, include_pubkey=True)
    return json.loads(wire.split("\n", 1)[1])


def envelope_msg(env):
    from beacon_skill.a2a.mapping import envelope_to_message

    return envelope_to_message(env)


def plain_msg(text="hello"):
    return models.make_message(models.ROLE_USER, [models.text_part(text)])


def post(client, method, params, req_id="s1"):
    return client.post(
        "/a2a",
        data=json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}),
        content_type="application/json",
    )


def parse_sse(body: bytes):
    """Minimal SSE parser for test assertions: list of (event, data-json)."""
    out = []
    for block in body.decode("utf-8").split("\n\n"):
        if not block.strip():
            continue
        name, data = "message", []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
        out.append((name, json.loads("\n".join(data))))
    return out


# ── Server (Flask test client) ──


def test_card_advertises_streaming(server_ident):
    on = create_a2a_app(server_ident, url=BASE).test_client()
    off = create_a2a_app(server_ident, url=BASE, streaming=False).test_client()
    assert on.get(models.AGENT_CARD_PATH).get_json()["capabilities"]["streaming"] is True
    assert off.get(models.AGENT_CARD_PATH).get_json()["capabilities"]["streaming"] is False


def test_stream_events_and_signed_reply(server_ident, sender):
    app = create_a2a_app(server_ident, url=BASE)
    client = app.test_client()
    env = signed(sender)
    resp = post(client, models.METHOD_SEND_STREAMING, {"message": envelope_msg(env)})
    assert resp.status_code == 200
    assert resp.mimetype == models.SSE_MEDIA_TYPE
    assert resp.headers["Cache-Control"] == "no-store"
    events = parse_sse(resp.data)
    assert [n for n, _ in events] == ["message"] * 3
    rpcs = [d for _, d in events]
    assert all(r["jsonrpc"] == "2.0" and r["id"] == "s1" for r in rpcs)
    results = [r["result"] for r in rpcs]
    assert [list(r) for r in results] == [["task"], ["statusUpdate"], ["task"]]
    first, update, final = results[0]["task"], results[1]["statusUpdate"], results[2]["task"]
    assert first["status"]["state"] == models.TASK_STATE_SUBMITTED
    assert "message" not in first["status"]
    assert update["taskId"] == first["id"] == final["id"]
    assert update["contextId"] == final["contextId"]
    assert update["status"]["state"] == models.TASK_STATE_WORKING
    assert "final" not in update  # removed in 1.0
    assert final["status"]["state"] == models.TASK_STATE_COMPLETED
    assert final["metadata"]["beacon"]["inbound_verified"] is True
    reply = extract_envelope(final)
    assert reply is not None and reply["re"] == env["nonce"]
    assert codec.verify_envelope(reply) is True
    assert reply["agent_id"] == server_ident.agent_id
    # Stored like a SendMessage task.
    got = post(client, models.METHOD_GET_TASK, {"id": final["id"]}).get_json()["result"]
    assert got["status"]["state"] == models.TASK_STATE_COMPLETED


@pytest.mark.parametrize("method", [models.METHOD_SEND_STREAMING, "message/stream"])
def test_errors_before_stream_are_plain_json(server_ident, sender, method):
    client = create_a2a_app(server_ident, url=BASE).test_client()
    # missing message
    r = post(client, method, {})
    assert r.mimetype == "application/json"
    assert r.get_json()["error"]["code"] == models.ERR_INVALID_PARAMS
    # tampered envelope
    bad = signed(sender, text="original")
    bad["text"] = "tampered"
    r = post(client, method, {"message": envelope_msg(bad)})
    assert r.mimetype == "application/json"
    assert r.get_json()["error"]["code"] == models.ERR_INVALID_PARAMS
    # replay: first stream succeeds, the second is rejected before streaming
    env = signed(sender)
    assert post(client, method, {"message": envelope_msg(env)}).mimetype == models.SSE_MEDIA_TYPE
    r = post(client, method, {"message": envelope_msg(env)})
    assert r.mimetype == "application/json"
    body = r.get_json()
    assert body["error"]["code"] == models.ERR_INVALID_PARAMS
    assert body["error"]["data"]["reason"] == "replay_nonce"
    assert "Traceback" not in r.get_data(as_text=True)


def test_streaming_off_is_unsupported(server_ident):
    client = create_a2a_app(server_ident, url=BASE, streaming=False).test_client()
    for method in (models.METHOD_SEND_STREAMING, "message/stream"):
        r = post(client, method, {"message": plain_msg()})
        assert r.mimetype == "application/json"
        assert r.get_json()["error"]["code"] == models.ERR_UNSUPPORTED_OPERATION


def test_v03_alias_streams_v03_shapes(server_ident):
    client = create_a2a_app(server_ident, url=BASE).test_client()
    msg = {"kind": "message", "messageId": "m1", "role": "user",
           "parts": [{"kind": "text", "text": "hello v0.3"}]}
    r = post(client, "message/stream", {"message": msg})
    assert r.mimetype == models.SSE_MEDIA_TYPE
    results = [d["result"] for _, d in parse_sse(r.data)]
    assert [x["kind"] for x in results] == ["task", "status-update", "task"]
    assert results[0]["status"]["state"] == "submitted"
    assert results[1]["status"]["state"] == "working" and results[1]["final"] is False
    assert results[2]["status"]["state"] == "completed"
    assert results[2]["status"]["message"]["role"] == "agent"


@pytest.mark.parametrize("bound,expected", [(1, ["task"]), (2, ["task", "task"]), (3, ["task", "statusUpdate", "task"])])
def test_max_stream_events_keeps_final_task(server_ident, bound, expected):
    client = create_a2a_app(server_ident, url=BASE, max_stream_events=bound).test_client()
    results = [d["result"] for _, d in parse_sse(post(client, models.METHOD_SEND_STREAMING,
                                                      {"message": plain_msg()}).data)]
    assert [next(iter(x)) for x in results] == expected
    assert results[-1]["task"]["status"]["state"] == models.TASK_STATE_COMPLETED


def test_max_stream_events_must_be_positive(server_ident):
    with pytest.raises(ValueError):
        create_a2a_app(server_ident, url=BASE, max_stream_events=0)


def test_stream_body_bound_still_applies(server_ident):
    client = create_a2a_app(server_ident, url=BASE, max_body=1024).test_client()
    r = post(client, models.METHOD_SEND_STREAMING, {"message": plain_msg("x" * 4096)})
    assert r.status_code == 413
    assert r.get_json()["error"]["code"] == models.ERR_INVALID_REQUEST


# ── Client against the real server ──


@pytest.fixture
def live(server_ident):
    srv = A2AServer(server_ident, name="stream-srv")
    srv.start()
    yield srv
    srv.stop()


def test_client_stream_envelope_roundtrip(live, sender, server_ident):
    with A2AClient(live.url, timeout=5) as c:
        env = signed(sender)
        res = c.stream_envelope(env)
    assert res["reply_verified"] is True
    assert res["reply_signature"] == "valid"
    assert res["reply_agent_id"] == server_ident.agent_id
    assert res["result"]["status"]["state"] == models.TASK_STATE_COMPLETED
    assert [next(iter(e)) for e in res["events"]] == ["task", "statusUpdate", "task"]
    assert set(res) >= {"result", "reply_envelope", "reply_verified", "reply_agent_id",
                        "reply_claimed_agent_id", "reply_signature", "reply_unbound_reason"}


def test_client_stream_message_plain(live):
    with A2AClient(live.url, timeout=5) as c:
        events = list(c.stream_message(plain_msg()))
    assert [next(iter(e)) for e in events] == ["task", "statusUpdate", "task"]
    assert events[-1]["task"]["metadata"]["beacon"]["inbound_verified"] is False


def test_client_stream_errors_before_stream_raise(live, sender):
    with A2AClient(live.url, timeout=5) as c:
        bad = signed(sender, text="original")
        bad["text"] = "tampered"
        with pytest.raises(A2AError) as ei:
            c.stream_envelope(bad)
        assert ei.value.code == models.ERR_INVALID_PARAMS
        env = signed(sender)
        assert c.stream_envelope(env)["reply_verified"] is True
        with pytest.raises(A2AError) as ei:
            c.stream_envelope(env)
        assert ei.value.data["reason"] == "replay_nonce"


def test_client_falls_back_when_card_says_no_streaming(server_ident, sender):
    srv = A2AServer(server_ident, streaming=False)
    srv.start()
    try:
        with A2AClient(srv.url, timeout=5) as c:
            res = c.stream_envelope(signed(sender))
    finally:
        srv.stop()
    assert [next(iter(e)) for e in res["events"]] == ["task"]
    assert res["reply_verified"] is True


def test_reply_binding_rules_unchanged_for_stream(live, sender):
    """A reply bound to another request does not verify (re mismatch)."""
    with A2AClient(live.url, timeout=5) as c:
        env = signed(sender)
        res = c.stream_envelope(env)
        assert res["reply_verified"] is True
        from beacon_skill.a2a.client import _bind_reply

        other = signed(sender)
        rebound = _bind_reply(other, res["result"], None)
        assert rebound["reply_verified"] is False
        assert rebound["reply_signature"] == "unbound"
        assert rebound["reply_unbound_reason"] == "reply_re_mismatch"


# ── Client bounds against a raw-socket stub ──


class Stub:
    """HTTP/1.1 stub: serves a card on GET and lets ``on_post`` write the raw answer."""

    def __init__(self, on_post, *, legacy=False, streaming=True):
        self.on_post = on_post
        self.requests = []
        self.lsock = socket.socket()
        self.lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(8)
        self.lsock.settimeout(0.2)
        self.base = "http://127.0.0.1:%d" % self.lsock.getsockname()[1]
        self.card = {
            "name": "stub", "description": "stub agent", "version": "1",
            "supportedInterfaces": [{"url": self.base + "/a2a", "protocolBinding": "JSONRPC",
                                     "protocolVersion": "0.3" if legacy else "1.0"}],
            "capabilities": {"streaming": streaming},
            "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"], "skills": [],
        }
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.lsock.accept()
            except OSError:
                continue
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, body = data.split(b"\r\n\r\n", 1)
            length = 0
            for line in head.split(b"\r\n")[1:]:
                k, _, v = line.partition(b":")
                if k.strip().lower() == b"content-length":
                    length = int(v.strip())
            while len(body) < length:
                body += conn.recv(65536)
            if head.startswith(b"GET"):
                payload = json.dumps(self.card).encode()
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                             + str(len(payload)).encode() + b"\r\nConnection: close\r\n\r\n" + payload)
                return
            req = json.loads(body)
            self.requests.append(req)
            self.on_post(conn, req, self)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self.stop.set()
        self.lsock.close()
        self.thread.join(timeout=5)


SSE_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"


def frame(req, result, *, event=None, sep=b"\n"):
    line = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}).encode()
    out = b"event: " + event.encode() + sep if event else b""
    return out + b"data: " + line + sep + sep


def task_result(state="TASK_STATE_COMPLETED", tid="t1"):
    return {"task": {"id": tid, "contextId": "c1", "status": {"state": state}}}


@pytest.fixture
def stub_factory():
    stubs = []

    def make(on_post, **kw):
        s = Stub(on_post, **kw)
        stubs.append(s)
        return s

    yield make
    for s in stubs:
        s.close()


def test_sse_framing_variants(stub_factory):
    def on_post(conn, req, stub):
        assert req["method"] == "SendStreamingMessage"
        conn.sendall(SSE_HEAD)
        conn.sendall(b": keep-alive comment\r\n\r\n")
        conn.sendall(frame(req, task_result("TASK_STATE_SUBMITTED"), sep=b"\r\n"))
        # statusUpdate split mid-line across writes, CR line endings, retry/id fields ignored
        upd = frame(req, {"statusUpdate": {"taskId": "t1", "contextId": "c1",
                                           "status": {"state": "TASK_STATE_WORKING"}}}, sep=b"\r")
        conn.sendall(b"id: 7\rretry: 10\r" + upd[:11])
        time.sleep(0.05)
        conn.sendall(upd[11:])
        # data split over two data: lines (joined with LF -> still valid JSON)
        body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": task_result()})
        half = body.index('"result"')  # split between tokens: LF join stays valid JSON
        conn.sendall(b"data: " + body[:half].encode() + b"\ndata:" + body[half:].encode() + b"\n\n")
        conn.sendall(b"data: {\"incomplete\": true}\n")  # no blank line: dropped

    stub = stub_factory(on_post)
    with A2AClient(stub.base, timeout=5) as c:
        events = list(c.stream_message(plain_msg()))
    assert [next(iter(e)) for e in events] == ["task", "statusUpdate", "task"]
    assert events[1]["statusUpdate"]["status"]["state"] == models.TASK_STATE_WORKING
    assert stub.requests[0]["params"]["configuration"] == {}


def test_sse_error_event_raises(stub_factory):
    def on_post(conn, req, stub):
        conn.sendall(SSE_HEAD + frame(req, task_result("TASK_STATE_SUBMITTED")))
        err = json.dumps({"jsonrpc": "2.0", "id": req["id"],
                          "error": {"code": -32603, "message": "boom"}}).encode()
        conn.sendall(b"event: error\ndata: " + err + b"\n\n")

    stub = stub_factory(on_post)
    with A2AClient(stub.base, timeout=5) as c:
        it = c.stream_message(plain_msg())
        assert "task" in next(it)
        with pytest.raises(A2AError) as ei:
            next(it)
    assert ei.value.code == -32603


def test_stream_event_id_mismatch_rejected(stub_factory):
    def on_post(conn, req, stub):
        conn.sendall(SSE_HEAD + frame({"id": "other"}, task_result()))

    stub = stub_factory(on_post)
    with A2AClient(stub.base, timeout=5) as c:
        with pytest.raises(A2AError) as ei:
            list(c.stream_message(plain_msg()))
    assert ei.value.code == models.ERR_INVALID_AGENT_RESPONSE


def test_oversized_event_rejected(stub_factory):
    def on_post(conn, req, stub):
        conn.sendall(SSE_HEAD + b"data: " + b"x" * 5000 + b"\n\n")

    stub = stub_factory(on_post)
    with A2AClient(stub.base, timeout=5, max_event_bytes=1024) as c:
        with pytest.raises(A2AError) as ei:
            list(c.stream_message(plain_msg()))
    assert ei.value.data["reason"] == "event_too_large"


def test_oversized_line_without_newline_rejected(stub_factory):
    def on_post(conn, req, stub):
        conn.sendall(SSE_HEAD + b"data: " + b"x" * 5000)
        time.sleep(1)

    stub = stub_factory(on_post)
    with A2AClient(stub.base, timeout=5, max_event_bytes=1024) as c:
        with pytest.raises(A2AError) as ei:
            list(c.stream_message(plain_msg()))
    assert ei.value.data["reason"] == "event_too_large"


def test_total_stream_bytes_bounded(stub_factory):
    def on_post(conn, req, stub):
        conn.sendall(SSE_HEAD)
        for i in range(20):
            conn.sendall(b": " + b"p" * 500 + b"\n")  # comments count toward the byte cap

    stub = stub_factory(on_post)
    with A2AClient(stub.base, timeout=5, max_response_bytes=4096) as c:
        with pytest.raises(A2AError) as ei:
            list(c.stream_message(plain_msg()))
    assert ei.value.data["reason"] == "response_too_large"


def test_event_count_bounded(stub_factory):
    def on_post(conn, req, stub):
        conn.sendall(SSE_HEAD + frame(req, task_result()) * 5)

    stub = stub_factory(on_post)
    with A2AClient(stub.base, timeout=5, max_stream_events=2) as c:
        with pytest.raises(A2AError) as ei:
            list(c.stream_message(plain_msg()))
    assert ei.value.data["reason"] == "too_many_events"


def test_stream_overall_deadline_against_drip(stub_factory):
    def on_post(conn, req, stub):
        conn.sendall(SSE_HEAD + frame(req, task_result("TASK_STATE_SUBMITTED")))
        for _ in range(200):  # one comment byte every 0.2 s, never an event
            if stub.stop.is_set():
                return
            conn.sendall(b":")
            time.sleep(0.2)

    stub = stub_factory(on_post)
    with A2AClient(stub.base, timeout=1.0) as c:
        it = c.stream_message(plain_msg())
        start = time.monotonic()
        assert "task" in next(it)
        with pytest.raises(A2AError) as ei:
            list(it)
        elapsed = time.monotonic() - start
    assert ei.value.data["reason"] == "timeout"
    assert elapsed < 2.5, elapsed


def drip_headers(conn, req, stub):
    conn.sendall(b"HTTP/1.1 200 OK\r\n")
    for _ in range(200):  # one header byte every 0.2 s: per-recv timeout never trips
        if stub.stop.is_set():
            return
        conn.sendall(b"X")
        time.sleep(0.2)


def test_header_phase_drip_hits_deadline_for_stream(stub_factory):
    stub = stub_factory(drip_headers)
    with A2AClient(stub.base, timeout=1.0) as c:
        c.get_card()
        start = time.monotonic()
        with pytest.raises(A2AError) as ei:
            list(c.stream_message(plain_msg()))
        elapsed = time.monotonic() - start
    assert ei.value.data["reason"] == "timeout"
    assert elapsed < 2.5, elapsed


def test_header_phase_drip_hits_deadline_for_send(stub_factory):
    stub = stub_factory(drip_headers)
    with A2AClient(stub.base, timeout=1.0) as c:
        c.get_card()
        start = time.monotonic()
        with pytest.raises(A2AError) as ei:
            c.send_message(plain_msg())
        elapsed = time.monotonic() - start
    assert ei.value.data["reason"] == "timeout"
    assert elapsed < 2.5, elapsed


def test_deadline_session_keeps_connections_working(live):
    """The adapter is transparent: keep-alive reuse and many calls still work."""
    s = _deadline_session()
    with A2AClient(live.url, timeout=5, session=s) as c:
        for _ in range(5):
            assert "status" in c.send_message(plain_msg())
    s.close()


def test_v03_peer_stream_uses_message_stream(stub_factory):
    def on_post(conn, req, stub):
        assert req["method"] == "message/stream"
        conn.sendall(SSE_HEAD)
        for result in (
            {"kind": "task", "id": "t1", "contextId": "c1", "status": {"state": "submitted"}},
            {"kind": "status-update", "taskId": "t1", "contextId": "c1",
             "status": {"state": "working"}, "final": False},
            {"kind": "artifact-update", "taskId": "t1", "contextId": "c1",
             "artifact": {"artifactId": "a1", "parts": [{"kind": "text", "text": "chunk"}]}},
            {"kind": "status-update", "taskId": "t1", "contextId": "c1", "final": True,
             "status": {"state": "completed", "message": {
                 "kind": "message", "messageId": "r1", "role": "agent",
                 "parts": [{"kind": "text", "text": "done"}]}}},
        ):
            conn.sendall(frame(req, result))

    stub = stub_factory(on_post, legacy=True)
    with A2AClient(stub.base, timeout=5) as c:
        events = list(c.stream_message(plain_msg()))
    assert [next(iter(e)) for e in events] == ["task", "statusUpdate", "artifactUpdate", "statusUpdate"]
    assert events[0]["task"]["status"]["state"] == models.TASK_STATE_SUBMITTED
    assert events[1]["statusUpdate"]["status"]["state"] == models.TASK_STATE_WORKING
    assert events[2]["artifactUpdate"]["artifact"]["parts"] == [{"text": "chunk"}]
    final = events[3]["statusUpdate"]
    assert final["status"]["state"] == models.TASK_STATE_COMPLETED
    assert final["status"]["message"]["role"] == models.ROLE_AGENT
    assert all("kind" not in next(iter(e.values())) for e in events)
    assert stub.requests[0]["params"]["message"]["kind"] == "message"


def test_fold_applies_updates_to_task():
    from beacon_skill.a2a.client import _fold_stream

    events = [
        {"task": {"id": "t1", "contextId": "c1", "status": {"state": "TASK_STATE_SUBMITTED"}}},
        {"artifactUpdate": {"taskId": "t1", "artifact": {"artifactId": "a", "parts": [{"text": "x"}]}}},
        {"artifactUpdate": {"taskId": "t1", "append": True,
                            "artifact": {"artifactId": "a", "parts": [{"text": "y"}]}}},
        {"statusUpdate": {"taskId": "t1", "status": {"state": "TASK_STATE_COMPLETED"}}},
    ]
    task = _fold_stream(events)
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert task["artifacts"] == [{"artifactId": "a", "parts": [{"text": "x"}, {"text": "y"}]}]
    with pytest.raises(A2AError):
        _fold_stream(events[:1] + [{"statusUpdate": {"taskId": "other", "status": {}}}])
    with pytest.raises(A2AError):
        _fold_stream([])


# ── Official a2a-sdk ──


def test_sdk_streaming_client_against_beacon_server(live, sender, server_ident):
    pytest.importorskip("a2a.client")
    from beacon_skill.a2a.loop import sdk_send
    from beacon_skill.a2a.mapping import message_to_inbound

    env = signed(sender)
    events = sdk_send(live.url, envelope_msg(env), 10.0, streaming=True)
    assert [next(iter(e)) for e in events] == ["task", "statusUpdate", "task"]
    assert events[1]["statusUpdate"]["status"]["state"] == models.TASK_STATE_WORKING
    final = events[-1]["task"]
    assert final["status"]["state"] == models.TASK_STATE_COMPLETED
    assert final["metadata"]["beacon"]["inbound_verified"] is True
    assert final["metadata"]["beacon"]["inbound_agent_id"] == sender.agent_id
    inbound = message_to_inbound(final["status"]["message"])  # after the protobuf hop
    assert inbound["verified"] is True and inbound["agent_id"] == server_ident.agent_id


def test_beacon_client_streams_from_sdk_server(sender):
    pytest.importorskip("a2a.server")
    from beacon_skill.a2a.sdk_peer import SDKPeer, sdk_server_available

    ok, reason = sdk_server_available()
    if not ok:
        pytest.skip(reason)

    class StreamingPeer(SDKPeer):
        def _card(self, base_url):
            card = super()._card(base_url)
            card.capabilities.streaming = True
            return card

    with StreamingPeer("beacon") as peer:
        with A2AClient(peer.url, timeout=10) as c:
            res = c.stream_envelope(signed(sender))
    assert res["events"], res
    assert res["result"]["status"]["state"] == models.TASK_STATE_COMPLETED
    assert res["reply_verified"] is True, (res["reply_signature"], res["reply_unbound_reason"])
    assert res["reply_agent_id"] == peer.identity.agent_id


def test_loop_has_streaming_roundtrip():
    from beacon_skill.a2a.loop import run_interop_loop

    result = run_interop_loop(timeout=10.0)
    checks = {c["name"]: c for c in result["checks"]}
    assert result["ok"] is True, result
    assert checks["streaming_roundtrip"]["ok"] is True
