# SPDX-License-Identifier: MIT
"""Official a2a-sdk client <-> Beacon A2A server (optional: needs `pip install beacon-skill[a2a]`)."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

pytest.importorskip("a2a.client")
pytest.importorskip("a2a.types")
json_format = pytest.importorskip("google.protobuf.json_format")

from a2a.client import ClientConfig, create_client  # noqa: E402
from a2a.types import (  # noqa: E402
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    SendMessageRequest,
)

from beacon_skill import codec, storage  # noqa: E402
from beacon_skill.a2a import models  # noqa: E402
from beacon_skill.a2a.card import verify_a2a_card_beacon  # noqa: E402
from beacon_skill.a2a.mapping import (  # noqa: E402
    envelope_to_message,
    extract_envelope,
    message_to_inbound,
)
from beacon_skill.a2a.server import A2AServer  # noqa: E402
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


@pytest.fixture
def server():
    ident = AgentIdentity.generate()
    srv = A2AServer(ident, store_inbox=False)
    srv.start()
    yield srv, ident
    srv.stop()


def _signed(identity):
    payload = {"kind": "hello", "text": "via official sdk", "ts": int(time.time())}
    wire = codec.encode_envelope(payload, version=2, identity=identity, include_pubkey=True)
    return json.loads(wire.split("\n", 1)[1])


def _run(coro_fn, timeout=20.0):
    return asyncio.run(asyncio.wait_for(coro_fn(), timeout))


def test_sdk_client_sends_beacon_envelope_and_reply_survives(server):
    srv, ident_b = server
    ident_a = AgentIdentity.generate()
    env = _signed(ident_a)
    proto_msg = json_format.ParseDict(envelope_to_message(env), Message())

    async def go():
        client = await create_client(srv.url, ClientConfig(streaming=False))
        try:
            events = []
            async for ev in client.send_message(SendMessageRequest(message=proto_msg)):
                events.append(json_format.MessageToDict(ev))
            task_id = events[0]["task"]["id"]
            got = json_format.MessageToDict(await client.get_task(GetTaskRequest(id=task_id)))
            cancel_err = None
            try:
                await client.cancel_task(CancelTaskRequest(id=task_id))
            except Exception as exc:  # TaskNotCancelableError
                cancel_err = exc
            return events, got, cancel_err
        finally:
            await client.close()

    events, got, cancel_err = _run(go)
    assert len(events) == 1 and "task" in events[0]  # 1.0 wrapped result parsed by the SDK
    task = events[0]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    beacon_meta = task["metadata"]["beacon"]
    # B verified A's envelope even after the SDK's protobuf hop (ints -> floats).
    assert beacon_meta["inbound_verified"] is True
    assert beacon_meta["inbound_agent_id"] == ident_a.agent_id
    assert beacon_meta["re"] == env["nonce"]

    # B's signed reply survives the SDK hop and still verifies at A.
    reply = extract_envelope(task)
    assert reply is not None and reply["agent_id"] == ident_b.agent_id
    as_message = task["status"]["message"]
    inbound = message_to_inbound(as_message)
    assert inbound["verified"] is True
    assert inbound["agent_id"] == ident_b.agent_id
    assert inbound["envelope"]["re"] == env["nonce"]

    assert got["id"] == task["id"]
    assert cancel_err is not None
    assert "cancel" in type(cancel_err).__name__.lower() or "-32002" in str(cancel_err)


def test_sdk_plain_message_is_unverified(server):
    srv, _ = server
    msg = Message(message_id="sdk-plain-1", role=models.ROLE_USER)
    part = msg.parts.add()
    part.text = "hello from the official sdk"

    async def go():
        client = await create_client(srv.url, ClientConfig(streaming=False))
        try:
            return [json_format.MessageToDict(ev) async for ev in client.send_message(SendMessageRequest(message=msg))]
        finally:
            await client.close()

    events = _run(go)
    meta = events[0]["task"]["metadata"]["beacon"]
    assert meta["inbound_verified"] is False
    assert meta["inbound_agent_id"] is None
    assert meta["re"] == "sdk-plain-1"


def test_sdk_resolves_our_card(server):
    from a2a.client.card_resolver import parse_agent_card

    import requests

    srv, ident = server
    card = requests.get(srv.url + models.AGENT_CARD_PATH, timeout=5).json()
    assert verify_a2a_card_beacon(card) == ident.agent_id
    proto_card = parse_agent_card(card)
    assert proto_card.supported_interfaces[0].url == srv.url + "/a2a"
    # The card survives a protobuf round trip and still binds the Beacon identity.
    roundtrip = json_format.MessageToDict(proto_card)
    assert verify_a2a_card_beacon(roundtrip) == ident.agent_id
