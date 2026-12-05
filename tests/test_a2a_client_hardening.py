# SPDX-License-Identifier: MIT
"""A2A client hardening (round-2 red-team findings), against raw-socket stubs.

- The header-phase deadline also holds on fresh HTTPS connections (a stalled
  TLS handshake, or headers dripped over TLS). urllib3 detaches the plain
  socket when it wraps it in TLS, so a watchdog that holds the plain socket
  object shuts down nothing.
- A stream may idle longer than the ctor ``timeout`` between events as long
  as the stream's own deadline has not passed (the official SDK server pings
  only every 15 s).
- Streaming asks for an uncompressed body, and a peer that compresses the
  event stream anyway is still decoded.
- A nesting bomb in a JSON body or an SSE event raises ``A2AError``, never a
  bare ``RecursionError``.
"""

from __future__ import annotations

import datetime
import gzip
import json
import socket
import ssl
import threading
import time
import zlib

import pytest

from beacon_skill.a2a import models
from beacon_skill.a2a.client import A2AClient, A2AError

BOMB = b"[" * 40000 + b"]" * 40000  # ~80 KB: under every size cap


def plain_msg(text="hello"):
    return models.make_message(models.ROLE_USER, [models.text_part(text)])


def _self_signed(tmp_path):
    x509 = pytest.importorskip("cryptography.x509")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    import ipaddress

    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                       critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(cert_path), str(key_path)


class RawServer:
    """Accepts TCP connections and hands each to ``on_conn(conn, server)`` in a thread."""

    def __init__(self, on_conn, *, tls=None, https=False):
        self.on_conn = on_conn
        self.tls = tls  # an ssl.SSLContext (server side) or None
        self.lsock = socket.socket()
        self.lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(8)
        self.lsock.settimeout(0.2)
        scheme = "https" if (tls or https) else "http"
        self.base = "%s://127.0.0.1:%d" % (scheme, self.lsock.getsockname()[1])
        self.card = {
            "name": "stub", "description": "stub agent", "version": "1",
            "supportedInterfaces": [{"url": self.base + "/a2a", "protocolBinding": "JSONRPC",
                                     "protocolVersion": "1.0"}],
            "capabilities": {"streaming": True},
            "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"], "skills": [],
        }
        self.requests = []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.lsock.accept()
            except OSError:
                continue
            threading.Thread(target=self._run, args=(conn,), daemon=True).start()

    def _run(self, conn):
        try:
            self.on_conn(conn, self)
        except (OSError, ssl.SSLError):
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


def read_request(conn):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            raise OSError("closed")
        data += chunk
    head, body = data.split(b"\r\n\r\n", 1)
    headers = {}
    for line in head.split(b"\r\n")[1:]:
        k, _, v = line.partition(b":")
        headers[k.strip().lower().decode()] = v.strip().decode()
    length = int(headers.get("content-length", "0"))
    while len(body) < length:
        body += conn.recv(65536)
    return head.split(b" ", 1)[0].decode(), headers, body


def send_card(conn, server):
    payload = json.dumps(server.card).encode()
    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                 + str(len(payload)).encode() + b"\r\nConnection: close\r\n\r\n" + payload)


def rpc_line(req, result):
    return json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}).encode()


def task_result(state="TASK_STATE_COMPLETED"):
    return {"task": {"id": "t1", "contextId": "c1", "status": {"state": state}}}


@pytest.fixture
def servers():
    made = []

    def make(on_conn, **kw):
        s = RawServer(on_conn, **kw)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


def _drip_forever(conn, server, data=b"X"):
    for _ in range(100):  # one byte every 0.2 s: the per-recv timeout never trips
        if server.stop.is_set():
            return
        conn.sendall(data)
        time.sleep(0.2)


# ── Header-phase deadline over HTTPS ──


def test_https_stalled_tls_handshake_hits_deadline(servers):
    """The server accepts TCP and then drips non-TLS bytes: the handshake never finishes."""
    def on_conn(conn, server):
        # A valid TLS 1.2 handshake record header announcing 16 KiB, then one
        # byte every 0.2 s: the client's handshake read never completes.
        conn.recv(65536)  # ClientHello
        conn.sendall(b"\x16\x03\x03\x40\x00")
        _drip_forever(conn, server, b"\x02")

    server = servers(on_conn, https=True)
    assert server.base.startswith("https://")
    with A2AClient(server.base, timeout=1.0, verify_ssl=False) as c:
        start = time.monotonic()
        with pytest.raises(A2AError) as ei:
            c._request("GET", server.base + "/.well-known/agent-card.json")
        elapsed = time.monotonic() - start
    assert ei.value.data["reason"] == "timeout", ei.value
    assert elapsed < 2.0, elapsed


def test_https_header_drip_hits_deadline(servers, tmp_path):
    cert, key = _self_signed(tmp_path)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)

    def on_conn(raw, server):
        conn = ctx.wrap_socket(raw, server_side=True)
        method, _, _ = read_request(conn)
        if method == "GET":
            send_card(conn, server)
            return
        conn.sendall(b"HTTP/1.1 200 OK\r\n")
        _drip_forever(conn, server)

    server = servers(on_conn, tls=ctx)
    with A2AClient(server.base, timeout=1.0, verify_ssl=False) as c:
        c.get_card()  # a fresh TLS connection that completes: the adapter is transparent
        for call in (lambda: c.send_message(plain_msg()),
                     lambda: list(c.stream_message(plain_msg()))):
            start = time.monotonic()
            with pytest.raises(A2AError) as ei:
                call()
            elapsed = time.monotonic() - start
            assert ei.value.data["reason"] == "timeout", ei.value
            assert elapsed < 3.0, elapsed


# ── Stream idle gaps longer than the ctor timeout ──


def test_stream_idle_gap_longer_than_ctor_timeout(servers):
    def on_conn(conn, server):
        method, _, body = read_request(conn)
        if method == "GET":
            send_card(conn, server)
            return
        req = json.loads(body)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
        conn.sendall(b"data: " + rpc_line(req, task_result("TASK_STATE_SUBMITTED")) + b"\n\n")
        time.sleep(1.6)  # longer than the client's ctor timeout (1.0 s)
        conn.sendall(b"data: " + rpc_line(req, task_result()) + b"\n\n")

    server = servers(on_conn)
    with A2AClient(server.base, timeout=1.0) as c:
        events = list(c.stream_message(plain_msg(), timeout=5.0))
    assert [e["task"]["status"]["state"] for e in events] == [
        models.TASK_STATE_SUBMITTED, models.TASK_STATE_COMPLETED]


def test_stream_idle_gap_still_bounded_by_stream_deadline(servers):
    def on_conn(conn, server):
        method, _, body = read_request(conn)
        if method == "GET":
            send_card(conn, server)
            return
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
        for _ in range(50):
            if server.stop.is_set():
                return
            time.sleep(0.1)

    server = servers(on_conn)
    with A2AClient(server.base, timeout=5.0) as c:
        start = time.monotonic()
        with pytest.raises(A2AError) as ei:
            list(c.stream_message(plain_msg(), timeout=1.0))
        elapsed = time.monotonic() - start
    assert ei.value.data["reason"] == "timeout"
    assert elapsed < 2.5, elapsed


# ── Content-Encoding on the event stream ──


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_compressed_event_stream_is_decoded(servers, encoding):
    def on_conn(conn, server):
        method, headers, body = read_request(conn)
        if method == "GET":
            send_card(conn, server)
            return
        server.requests.append(headers)
        req = json.loads(body)
        raw = (b"data: " + rpc_line(req, task_result("TASK_STATE_SUBMITTED")) + b"\n\n"
               + b"data: " + rpc_line(req, task_result()) + b"\n\n")
        packed = gzip.compress(raw) if encoding == "gzip" else zlib.compress(raw)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Encoding: "
                     + encoding.encode() + b"\r\nContent-Length: " + str(len(packed)).encode()
                     + b"\r\nConnection: close\r\n\r\n" + packed)

    server = servers(on_conn)
    with A2AClient(server.base, timeout=5.0) as c:
        events = list(c.stream_message(plain_msg()))
    assert [e["task"]["status"]["state"] for e in events] == [
        models.TASK_STATE_SUBMITTED, models.TASK_STATE_COMPLETED]
    # The client asks for an uncompressed stream in the first place.
    assert server.requests[0].get("accept-encoding") == "identity"


# ── Nesting bombs from a hostile peer ──


def _bomb_server(servers, *, sse):
    def on_conn(conn, server):
        method, _, _ = read_request(conn)
        if method == "GET":
            send_card(conn, server)
            return
        if sse:
            payload = b"data: " + BOMB + b"\n\n"
            ctype = b"text/event-stream"
        else:
            payload = BOMB
            ctype = b"application/json"
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: " + ctype + b"\r\nContent-Length: "
                     + str(len(payload)).encode() + b"\r\nConnection: close\r\n\r\n" + payload)

    return servers(on_conn)


def test_nesting_bomb_in_json_body_raises_a2a_error(servers):
    server = _bomb_server(servers, sse=False)
    with A2AClient(server.base, timeout=5.0) as c:
        with pytest.raises(A2AError) as ei:
            c.send_message(plain_msg())
    assert ei.value.code == models.ERR_INVALID_AGENT_RESPONSE
    assert ei.value.data["reason"] == "invalid_json"


def test_nesting_bomb_in_sse_event_raises_a2a_error(servers):
    server = _bomb_server(servers, sse=True)
    with A2AClient(server.base, timeout=5.0) as c:
        with pytest.raises(A2AError) as ei:
            list(c.stream_message(plain_msg()))
    assert ei.value.code == models.ERR_INVALID_AGENT_RESPONSE
    assert ei.value.data["reason"] == "invalid_json"
