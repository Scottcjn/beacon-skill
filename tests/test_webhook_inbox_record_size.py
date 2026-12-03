# SPDX-License-Identifier: MIT
"""Webhook inbox records hold one envelope each, and requests are capped by envelope count.

Covers both backends (stdlib ``WebhookHandler`` and ``FastAPIWebhookServer``).
"""

from __future__ import annotations

import asyncio
import io
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from beacon_skill import storage
from beacon_skill.codec import encode_envelope
from beacon_skill.guard import clear_nonce_cache
from beacon_skill.inbox import read_inbox
from beacon_skill.transports.webhook import WebhookHandler
from beacon_skill.transports.webhook_inbox import MAX_ENVELOPES_PER_REQUEST


class _FakeHeaders(dict):
    def get(self, key: str, default: Any = None) -> Any:
        key_l = key.lower()
        for k, v in self.items():
            if k.lower() == key_l:
                return v
        return default


class _FakeRequest:
    def __init__(self, body_bytes: bytes) -> None:
        self._body = body_bytes
        self.headers = _FakeHeaders({"Content-Length": str(len(body_bytes))})
        self.client = SimpleNamespace(host="127.0.0.1")

    async def body(self) -> bytes:
        return self._body


@pytest.fixture
def isolated_beacon_dir(tmp_path, monkeypatch):
    beacon_dir = tmp_path / ".beacon"
    beacon_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("BEACON_INBOX_PATH", raising=False)
    monkeypatch.setattr(storage, "_dir", lambda: beacon_dir)
    clear_nonce_cache()
    return beacon_dir


def _fastapi_endpoint():
    fastapi = pytest.importorskip("fastapi")
    pytest.importorskip("pydantic")
    from beacon_skill.transports.webhook_fastapi import FastAPIWebhookServer

    server = FastAPIWebhookServer(host="127.0.0.1", port=0)
    for route in server.app.routes:
        if getattr(route, "path", None) == "/beacon/inbox" and "POST" in (getattr(route, "methods", None) or set()):
            return route.endpoint, fastapi.HTTPException
    raise AssertionError("POST /beacon/inbox route not registered")


def _stdlib_post(body_bytes: bytes):
    handler = object.__new__(WebhookHandler)
    handler.path = "/beacon/inbox"
    handler.headers = {"Content-Length": str(len(body_bytes))}
    handler.client_address = ("127.0.0.1", 12345)
    handler.server = type("FakeServer", (), {"beacon_rate_limiter": None})()
    handler.rfile = io.BytesIO(body_bytes)
    handler.wfile = io.BytesIO()
    sent = {}

    def _send_json(status, data):
        sent["status"] = status
        sent["data"] = data

    handler._send_json = _send_json
    handler.do_POST()
    return sent["status"], sent["data"]


def _unsigned_envelopes(n: int, pad: int = 200) -> list[dict]:
    return [
        {"kind": "hello", "nonce": f"env_{i:03d}", "text": f"msg {i} " + "x" * pad}
        for i in range(n)
    ]


def _inbox_records() -> list[dict]:
    return storage.read_jsonl("inbox.jsonl")


def _inbox_bytes() -> int:
    path = storage._safe_path("inbox.jsonl")
    return path.stat().st_size if path.exists() else 0


def _assert_one_envelope_per_record(envelopes: list[dict], body: bytes, platform: str) -> None:
    records = _inbox_records()
    assert len(records) == len(envelopes)
    for env, rec in zip(envelopes, records):
        assert rec["platform"] == platform
        assert rec["envelopes"] == [env]
        # The record's text is that envelope alone, not the request body.
        assert rec["text"] != body.decode("utf-8")
        assert json.loads(rec["text"]) == env
        assert len(rec["text"]) < len(body) / 4

    # Total bytes written are linear in the body size, not envelopes x body.
    assert _inbox_bytes() < 3 * len(body) + 512 * len(envelopes)

    # read_inbox still yields one entry per envelope with the right payload.
    entries = read_inbox(kind="hello")
    assert [e["envelope"]["nonce"] for e in entries] == [e["nonce"] for e in envelopes]


def test_stdlib_multi_envelope_body_writes_one_small_record_each(isolated_beacon_dir):
    envelopes = _unsigned_envelopes(20)
    body = json.dumps(envelopes).encode("utf-8")

    status, data = _stdlib_post(body)

    assert status == 200
    assert data["received"] == 20
    _assert_one_envelope_per_record(envelopes, body, "webhook")


def test_fastapi_multi_envelope_body_writes_one_small_record_each(isolated_beacon_dir):
    endpoint, _ = _fastapi_endpoint()
    envelopes = _unsigned_envelopes(20)
    body = json.dumps(envelopes).encode("utf-8")

    resp = asyncio.run(endpoint(_FakeRequest(body)))

    assert resp.ok is True
    assert resp.received == 20
    _assert_one_envelope_per_record(envelopes, body, "webhook-fastapi")


def test_stdlib_accepts_exactly_the_envelope_limit(isolated_beacon_dir):
    envelopes = _unsigned_envelopes(MAX_ENVELOPES_PER_REQUEST, pad=0)
    status, data = _stdlib_post(json.dumps(envelopes).encode("utf-8"))
    assert status == 200
    assert data["received"] == MAX_ENVELOPES_PER_REQUEST
    assert len(_inbox_records()) == MAX_ENVELOPES_PER_REQUEST


def test_stdlib_rejects_too_many_envelopes_without_writing(isolated_beacon_dir):
    envelopes = _unsigned_envelopes(MAX_ENVELOPES_PER_REQUEST + 1, pad=0)
    status, data = _stdlib_post(json.dumps(envelopes).encode("utf-8"))

    assert status == 413
    assert data["ok"] is False
    assert data["error"] == "too_many_envelopes"
    assert data["max_envelopes"] == MAX_ENVELOPES_PER_REQUEST
    assert _inbox_bytes() == 0


def test_stdlib_rejects_too_many_empty_objects(isolated_beacon_dir):
    # A list of empty objects is accepted as legacy-unsigned envelopes, so it
    # must count against the cap like any other envelope.
    status, data = _stdlib_post(json.dumps([{}] * 500).encode("utf-8"))
    assert status == 413
    assert data["error"] == "too_many_envelopes"
    assert _inbox_bytes() == 0


def test_stdlib_rejects_too_many_embedded_text_envelopes(isolated_beacon_dir):
    now = int(time.time())
    blob = "\n".join(
        encode_envelope({"kind": "hello", "text": f"t{i}", "ts": now, "nonce": f"raw_{i}"}, version=1)
        for i in range(MAX_ENVELOPES_PER_REQUEST + 1)
    )
    status, data = _stdlib_post(blob.encode("utf-8"))
    assert status == 413
    assert data["error"] == "too_many_envelopes"
    assert _inbox_bytes() == 0


def test_fastapi_rejects_too_many_envelopes_without_writing(isolated_beacon_dir):
    endpoint, http_exc_cls = _fastapi_endpoint()
    envelopes = _unsigned_envelopes(MAX_ENVELOPES_PER_REQUEST + 1, pad=0)

    with pytest.raises(http_exc_cls) as exc:
        asyncio.run(endpoint(_FakeRequest(json.dumps(envelopes).encode("utf-8"))))

    assert exc.value.status_code == 413
    assert exc.value.detail["error"] == "too_many_envelopes"
    assert exc.value.detail["max_envelopes"] == MAX_ENVELOPES_PER_REQUEST
    assert _inbox_bytes() == 0


def test_fastapi_rejects_too_many_wrapped_text_envelopes(isolated_beacon_dir):
    endpoint, http_exc_cls = _fastapi_endpoint()
    now = int(time.time())
    wrapped = {
        "text": "\n".join(
            encode_envelope({"kind": "hello", "text": f"t{i}", "ts": now, "nonce": f"wr_{i}"}, version=1)
            for i in range(MAX_ENVELOPES_PER_REQUEST + 1)
        )
    }

    with pytest.raises(http_exc_cls) as exc:
        asyncio.run(endpoint(_FakeRequest(json.dumps(wrapped).encode("utf-8"))))

    assert exc.value.status_code == 413
    assert _inbox_bytes() == 0
