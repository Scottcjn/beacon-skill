# SPDX-License-Identifier: MIT
"""A2A wire constants, builders and validators (beacon_skill.a2a.models)."""

from __future__ import annotations

import uuid

import pytest

from beacon_skill.a2a import models as m


def test_constants_match_spec_notes():
    assert m.A2A_PROTOCOL_VERSION == "1.0"
    assert m.JSONRPC_VERSION == "2.0"
    assert (m.METHOD_SEND, m.METHOD_GET_TASK, m.METHOD_CANCEL_TASK) == (
        "SendMessage",
        "GetTask",
        "CancelTask",
    )
    assert m.LEGACY_METHOD_ALIASES == {
        "message/send": "SendMessage",
        "tasks/get": "GetTask",
        "tasks/cancel": "CancelTask",
    }
    assert m.AGENT_CARD_PATH == "/.well-known/agent-card.json"
    assert "/.well-known/agent.json" in m.LEGACY_AGENT_CARD_PATHS
    assert m.TERMINAL_STATES <= m.TASK_STATES
    assert m.TERMINAL_STATES == {
        "TASK_STATE_COMPLETED",
        "TASK_STATE_FAILED",
        "TASK_STATE_CANCELED",
        "TASK_STATE_REJECTED",
    }
    assert m.ROLE_USER == "ROLE_USER" and m.ROLE_AGENT == "ROLE_AGENT"
    assert m.BEACON_EXTENSION_URI.endswith("#beacon-envelope-extension-v1")
    assert m.BEACON_ENVELOPE_MEDIA_TYPE == "application/vnd.beacon.envelope+json"


def test_error_codes():
    assert (m.ERR_PARSE, m.ERR_INVALID_REQUEST, m.ERR_METHOD_NOT_FOUND) == (-32700, -32600, -32601)
    assert (m.ERR_INVALID_PARAMS, m.ERR_INTERNAL) == (-32602, -32603)
    assert m.ERR_TASK_NOT_FOUND == -32001
    assert m.ERR_TASK_NOT_CANCELABLE == -32002
    assert m.ERR_UNSUPPORTED_OPERATION == -32004
    assert m.ERR_CONTENT_TYPE_NOT_SUPPORTED == -32005


def test_validation_error_carries_code():
    exc = m.A2AValidationError("bad")
    assert isinstance(exc, ValueError)
    assert exc.code == m.ERR_INVALID_PARAMS
    assert m.A2AValidationError("x", m.ERR_INVALID_REQUEST).code == m.ERR_INVALID_REQUEST


def test_new_id_is_uuid4():
    a, b = m.new_id(), m.new_id()
    assert a != b
    assert uuid.UUID(a).version == 4


def test_builders_emit_current_shape():
    tp = m.text_part("hi")
    dp = m.data_part({"x": 1}, m.BEACON_ENVELOPE_MEDIA_TYPE)
    assert tp == {"text": "hi"}
    assert dp == {"data": {"x": 1}, "mediaType": m.BEACON_ENVELOPE_MEDIA_TYPE}
    assert "kind" not in tp and "kind" not in dp
    assert m.data_part({"x": 1}) == {"data": {"x": 1}}

    msg = m.make_message("user", [tp], context_id="c1", metadata={"a": 1}, extensions=["urn:x"])
    assert msg["role"] == m.ROLE_USER  # legacy role normalized
    assert msg["contextId"] == "c1"
    assert msg["metadata"] == {"a": 1}
    assert msg["extensions"] == ["urn:x"]
    assert isinstance(msg["messageId"], str) and msg["messageId"]
    assert "taskId" not in msg

    task = m.make_task(state="completed", message=msg, task_id="t1")
    assert task["id"] == "t1"
    assert task["status"]["state"] == m.TASK_STATE_COMPLETED
    assert task["status"]["message"]["taskId"] == "t1"
    assert task["status"]["message"]["contextId"] == "c1"  # kept from message
    assert task["status"]["timestamp"].endswith("Z")
    assert "kind" not in task

    art = m.make_artifact([tp], name="out")
    assert art["parts"] == [tp] and art["name"] == "out" and art["artifactId"]


def test_make_task_rejects_unknown_state():
    with pytest.raises(m.A2AValidationError):
        m.make_task(state="bogus")
    with pytest.raises(m.A2AValidationError):
        m.make_message("robot", [m.text_part("x")])


def test_jsonrpc_envelopes():
    assert m.jsonrpc_result(1, {"a": 1}) == {"jsonrpc": "2.0", "id": 1, "result": {"a": 1}}
    err = m.jsonrpc_error("x", -32600, "nope")
    assert err == {"jsonrpc": "2.0", "id": "x", "error": {"code": -32600, "message": "nope"}}
    assert m.jsonrpc_error(None, -32602, "bad", {"reason": "r"})["error"]["data"] == {"reason": "r"}


def test_part_readers_accept_both_shapes():
    assert m.part_text({"text": "a"}) == "a"
    assert m.part_text({"kind": "text", "text": "b"}) == "b"
    assert m.part_text({"kind": "data", "data": {}}) is None
    assert m.part_text("nope") is None
    assert m.part_data({"data": {"k": 1}}) == {"k": 1}
    assert m.part_data({"kind": "data", "data": {"k": 2}}) == {"k": 2}
    assert m.part_data({"data": [1, 2]}) is None
    assert m.part_data({"kind": "text", "text": "x"}) is None
    parts = list(m.iter_parts({"parts": [{"text": "a"}, "junk", {"data": {}}]}))
    assert parts == [{"text": "a"}, {"data": {}}]
    assert list(m.iter_parts(None)) == []
    assert list(m.iter_parts({"parts": "x"})) == []


def _msg(**over):
    base = {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "hi"}]}
    base.update(over)
    return base


def test_validate_message_accepts_current_shape_and_copies():
    raw = _msg(contextId="c", metadata={"z": 1}, extensions=["urn:a"])
    out = m.validate_message(raw)
    assert out == raw
    assert out is not raw


def test_validate_message_accepts_legacy_v03_shape():
    legacy = {
        "kind": "message",
        "messageId": "m2",
        "role": "user",
        "parts": [
            {"kind": "text", "text": "hello"},
            {"kind": "data", "data": {"beacon_envelope": {"k": 1}}},
            {"kind": "file", "file": {"uri": "https://x/y", "mimeType": "text/plain", "name": "y"}},
            {"kind": "file", "file": {"bytes": "aGk="}},
        ],
    }
    out = m.validate_message(legacy)
    assert out["role"] == m.ROLE_USER
    assert "kind" not in out
    assert out["parts"][0] == {"text": "hello"}
    assert out["parts"][1] == {"data": {"beacon_envelope": {"k": 1}}}
    assert out["parts"][2] == {"url": "https://x/y", "mediaType": "text/plain", "filename": "y"}
    assert out["parts"][3] == {"raw": "aGk="}
    assert all("kind" not in p for p in out["parts"])


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        "msg",
        _msg(messageId=""),
        _msg(messageId=5),
        _msg(role="robot"),
        _msg(parts=[]),
        _msg(parts="x"),
        _msg(parts=["x"]),
        _msg(parts=[{}]),
        _msg(parts=[{"text": "a", "data": {}}]),  # two members
        _msg(parts=[{"text": 5}]),
        _msg(parts=[{"kind": "weird"}]),
        _msg(parts=[{"kind": "text", "text": 1}]),
        _msg(parts=[{"kind": "data"}]),
        _msg(parts=[{"kind": "file", "file": {}}]),
        _msg(contextId=3),
        _msg(metadata="m"),
        _msg(extensions=[1]),
        _msg(referenceTaskIds="t"),
    ],
)
def test_validate_message_rejects_malformed(bad):
    with pytest.raises(m.A2AValidationError) as ei:
        m.validate_message(bad)
    assert ei.value.code == m.ERR_INVALID_PARAMS


def test_validate_message_part_bound():
    msg = _msg(parts=[{"text": str(i)} for i in range(5)])
    assert len(m.validate_message(msg, max_parts=5)["parts"]) == 5
    with pytest.raises(m.A2AValidationError, match="too many parts"):
        m.validate_message(msg, max_parts=4)


def test_normalize_helpers():
    assert m.normalize_role("agent") == m.ROLE_AGENT
    assert m.normalize_state("input-required") == m.TASK_STATE_INPUT_REQUIRED
    assert m.normalize_state(m.TASK_STATE_WORKING) == m.TASK_STATE_WORKING
    with pytest.raises(m.A2AValidationError):
        m.normalize_state("unknown")  # v0.3 'unknown' has no 1.0 equivalent
