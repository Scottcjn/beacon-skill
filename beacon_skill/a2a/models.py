"""A2A wire constants, builders and validators (pure: no I/O).

Wire values follow ``docs/a2a/SPEC_NOTES.md`` (A2A protocol 1.0, proto-JSON
camelCase). Builders always emit the **current** (1.0) shape. Readers
(``iter_parts`` / ``part_text`` / ``part_data`` / ``validate_message``) also
accept the v0.3 shape (``kind`` discriminators, lowercase states and roles).
"""

from __future__ import annotations

import datetime as _dt
import uuid
from typing import Any, Dict, Iterator, List, Optional

# ── Protocol / transport ──

A2A_PROTOCOL_VERSION = "1.0"
LEGACY_PROTOCOL_VERSION = "0.3"
JSONRPC_VERSION = "2.0"
PROTOCOL_BINDING_JSONRPC = "JSONRPC"

A2A_VERSION_HEADER = "A2A-Version"
A2A_EXTENSIONS_HEADER = "A2A-Extensions"
LEGACY_EXTENSIONS_HEADER = "X-A2A-Extensions"

# ── JSON-RPC methods ──

METHOD_SEND = "SendMessage"
METHOD_GET_TASK = "GetTask"
METHOD_CANCEL_TASK = "CancelTask"

#: v0.3 method names -> current names (accepted server-side).
LEGACY_METHOD_ALIASES: Dict[str, str] = {
    "message/send": METHOD_SEND,
    "tasks/get": METHOD_GET_TASK,
    "tasks/cancel": METHOD_CANCEL_TASK,
}

#: Streaming send (answered with ``text/event-stream``). Kept out of
#: ``LEGACY_METHOD_ALIASES`` because its answer is not a single JSON body.
METHOD_SEND_STREAMING = "SendStreamingMessage"
LEGACY_STREAMING_ALIASES: Dict[str, str] = {"message/stream": METHOD_SEND_STREAMING}

#: SSE media type for streaming answers. Each SSE ``data:`` field carries one
#: complete JSON-RPC response object whose ``result`` is a StreamResponse:
#: 1.0 wraps it as exactly one of ``{"task"}``, ``{"message"}``,
#: ``{"statusUpdate"}``, ``{"artifactUpdate"}``; v0.3 sends the bare object
#: with ``kind`` ``task`` / ``message`` / ``status-update`` / ``artifact-update``.
SSE_MEDIA_TYPE = "text/event-stream"
STREAM_RESULT_KEYS = ("task", "message", "statusUpdate", "artifactUpdate")
#: v0.3 ``kind`` of a streamed bare object -> 1.0 StreamResponse key.
LEGACY_STREAM_KINDS: Dict[str, str] = {
    "task": "task",
    "message": "message",
    "status-update": "statusUpdate",
    "artifact-update": "artifactUpdate",
}

# ── Task states ──

TASK_STATE_SUBMITTED = "TASK_STATE_SUBMITTED"
TASK_STATE_WORKING = "TASK_STATE_WORKING"
TASK_STATE_COMPLETED = "TASK_STATE_COMPLETED"
TASK_STATE_FAILED = "TASK_STATE_FAILED"
TASK_STATE_CANCELED = "TASK_STATE_CANCELED"
TASK_STATE_INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
TASK_STATE_REJECTED = "TASK_STATE_REJECTED"
TASK_STATE_AUTH_REQUIRED = "TASK_STATE_AUTH_REQUIRED"

TASK_STATES = frozenset({
    TASK_STATE_SUBMITTED,
    TASK_STATE_WORKING,
    TASK_STATE_COMPLETED,
    TASK_STATE_FAILED,
    TASK_STATE_CANCELED,
    TASK_STATE_INPUT_REQUIRED,
    TASK_STATE_REJECTED,
    TASK_STATE_AUTH_REQUIRED,
})
TERMINAL_STATES = frozenset({
    TASK_STATE_COMPLETED,
    TASK_STATE_FAILED,
    TASK_STATE_CANCELED,
    TASK_STATE_REJECTED,
})

#: v0.3 lowercase states -> current names (input only). ``unknown`` has no
#: 1.0 equivalent and is deliberately absent.
LEGACY_TASK_STATES: Dict[str, str] = {
    "submitted": TASK_STATE_SUBMITTED,
    "working": TASK_STATE_WORKING,
    "completed": TASK_STATE_COMPLETED,
    "failed": TASK_STATE_FAILED,
    "canceled": TASK_STATE_CANCELED,
    "input-required": TASK_STATE_INPUT_REQUIRED,
    "rejected": TASK_STATE_REJECTED,
    "auth-required": TASK_STATE_AUTH_REQUIRED,
}

# ── Roles ──

ROLE_USER = "ROLE_USER"
ROLE_AGENT = "ROLE_AGENT"
ROLES = frozenset({ROLE_USER, ROLE_AGENT})
LEGACY_ROLES: Dict[str, str] = {"user": ROLE_USER, "agent": ROLE_AGENT}

# ── Agent Card ──

AGENT_CARD_PATH = "/.well-known/agent-card.json"
LEGACY_AGENT_CARD_PATHS = ("/.well-known/agent.json",)

# ── Beacon extension ──

BEACON_EXTENSION_URI = (
    "https://github.com/Scottcjn/beacon-skill/blob/main/docs/A2A_INTEROP.md"
    "#beacon-envelope-extension-v1"
)
BEACON_ENVELOPE_MEDIA_TYPE = "application/vnd.beacon.envelope+json"

# ── JSON-RPC error codes ──

ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603
ERR_TASK_NOT_FOUND = -32001
ERR_TASK_NOT_CANCELABLE = -32002
ERR_PUSH_NOTIFICATION_NOT_SUPPORTED = -32003
ERR_UNSUPPORTED_OPERATION = -32004
ERR_CONTENT_TYPE_NOT_SUPPORTED = -32005
ERR_INVALID_AGENT_RESPONSE = -32006
ERR_EXTENDED_CARD_NOT_CONFIGURED = -32007
ERR_EXTENSION_SUPPORT_REQUIRED = -32008
ERR_VERSION_NOT_SUPPORTED = -32009

# Part members that discriminate a 1.0 Part (exactly one must be present).
_PART_MEMBERS = ("text", "raw", "url", "data")


class A2AValidationError(ValueError):
    """Invalid A2A input. ``code`` is the JSON-RPC error code to return."""

    def __init__(self, message: str, code: int = ERR_INVALID_PARAMS):
        super().__init__(message)
        self.code = int(code)


# ── Small helpers ──


def new_id() -> str:
    """Return a fresh uuid4 string."""
    return str(uuid.uuid4())


def _now_rfc3339() -> str:
    now = _dt.datetime.now(_dt.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (now.microsecond // 1000)


def normalize_role(role: Any) -> str:
    """Map a 1.0 or v0.3 role to the 1.0 name; raise on anything else."""
    if isinstance(role, str):
        if role in ROLES:
            return role
        mapped = LEGACY_ROLES.get(role.lower())
        if mapped:
            return mapped
    raise A2AValidationError(f"invalid role: {role!r}")


def normalize_state(state: Any) -> str:
    """Map a 1.0 or v0.3 task state to the 1.0 name; raise on anything else."""
    if isinstance(state, str):
        if state in TASK_STATES:
            return state
        mapped = LEGACY_TASK_STATES.get(state.lower())
        if mapped:
            return mapped
    raise A2AValidationError(f"invalid task state: {state!r}")


# ── Builders (emit the 1.0 shape) ──


def text_part(text: str) -> Dict[str, Any]:
    return {"text": str(text)}


def data_part(data: Dict[str, Any], media_type: Optional[str] = None) -> Dict[str, Any]:
    part: Dict[str, Any] = {"data": data}
    if media_type:
        part["mediaType"] = media_type
    return part


def make_message(
    role: str,
    parts: List[Dict[str, Any]],
    *,
    message_id: Optional[str] = None,
    context_id: Optional[str] = None,
    task_id: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    extensions: Optional[List[str]] = None,
) -> Dict[str, Any]:
    msg: Dict[str, Any] = {
        "messageId": message_id or new_id(),
        "role": normalize_role(role),
        "parts": list(parts),
    }
    if context_id:
        msg["contextId"] = context_id
    if task_id:
        msg["taskId"] = task_id
    if metadata:
        msg["metadata"] = metadata
    if extensions:
        msg["extensions"] = list(extensions)
    return msg


def make_artifact(
    parts: List[Dict[str, Any]],
    *,
    artifact_id: Optional[str] = None,
    name: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    art: Dict[str, Any] = {"artifactId": artifact_id or new_id(), "parts": list(parts)}
    if name:
        art["name"] = name
    if metadata:
        art["metadata"] = metadata
    return art


def make_task(
    *,
    task_id: Optional[str] = None,
    context_id: Optional[str] = None,
    state: str,
    message: Optional[Dict[str, Any]] = None,
    artifacts: Optional[List[Dict[str, Any]]] = None,
    history: Optional[List[Dict[str, Any]]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a 1.0 Task. ``state`` may be a 1.0 or v0.3 name; 1.0 is emitted.

    A status ``message`` is copied and given the task's ``taskId`` /
    ``contextId`` when it does not already carry them.
    """
    tid = task_id or new_id()
    cid = context_id or new_id()
    status: Dict[str, Any] = {"state": normalize_state(state), "timestamp": _now_rfc3339()}
    if message is not None:
        status_msg = dict(message)
        status_msg.setdefault("taskId", tid)
        status_msg.setdefault("contextId", cid)
        status["message"] = status_msg
    task: Dict[str, Any] = {"id": tid, "contextId": cid, "status": status}
    if artifacts:
        task["artifacts"] = list(artifacts)
    if history:
        task["history"] = list(history)
    if metadata:
        task["metadata"] = metadata
    return task


def jsonrpc_result(req_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "result": result}


def jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "error": err}


# ── Readers (accept 1.0 and v0.3 shapes) ──


def iter_parts(msg_or_artifact: Any) -> Iterator[Dict[str, Any]]:
    """Yield the dict parts of a Message or Artifact; ignore anything malformed."""
    if not isinstance(msg_or_artifact, dict):
        return
    parts = msg_or_artifact.get("parts")
    if not isinstance(parts, list):
        return
    for part in parts:
        if isinstance(part, dict):
            yield part


def part_text(part: Any) -> Optional[str]:
    """Text of a text part (1.0 ``{"text"}`` or v0.3 ``{"kind":"text"}``), else None."""
    if not isinstance(part, dict):
        return None
    kind = part.get("kind")
    if kind is not None and kind != "text":
        return None
    text = part.get("text")
    return text if isinstance(text, str) else None


def part_data(part: Any) -> Optional[Dict[str, Any]]:
    """Object payload of a data part (1.0 ``{"data"}`` or v0.3 ``{"kind":"data"}``), else None."""
    if not isinstance(part, dict):
        return None
    kind = part.get("kind")
    if kind is not None and kind != "data":
        return None
    data = part.get("data")
    return data if isinstance(data, dict) else None


def _normalize_part(part: Any, index: int) -> Dict[str, Any]:
    """Validate one part and return it in the 1.0 shape."""
    if not isinstance(part, dict):
        raise A2AValidationError(f"parts[{index}] must be an object")
    kind = part.get("kind")
    out: Dict[str, Any] = {}
    if kind is not None:
        # v0.3 shape.
        if kind == "text":
            if not isinstance(part.get("text"), str):
                raise A2AValidationError(f"parts[{index}].text must be a string")
            out["text"] = part["text"]
        elif kind == "data":
            if "data" not in part:
                raise A2AValidationError(f"parts[{index}].data is missing")
            out["data"] = part["data"]
        elif kind == "file":
            f = part.get("file")
            if not isinstance(f, dict):
                raise A2AValidationError(f"parts[{index}].file must be an object")
            if isinstance(f.get("bytes"), str):
                out["raw"] = f["bytes"]
            elif isinstance(f.get("uri"), str):
                out["url"] = f["uri"]
            else:
                raise A2AValidationError(f"parts[{index}].file needs bytes or uri")
            if isinstance(f.get("mimeType"), str):
                out["mediaType"] = f["mimeType"]
            if isinstance(f.get("name"), str):
                out["filename"] = f["name"]
        else:
            raise A2AValidationError(f"parts[{index}] has unknown kind {kind!r}")
    else:
        present = [m for m in _PART_MEMBERS if m in part]
        if len(present) != 1:
            raise A2AValidationError(
                f"parts[{index}] must contain exactly one of text/raw/url/data"
            )
        member = present[0]
        value = part[member]
        if member in ("text", "raw", "url") and not isinstance(value, str):
            raise A2AValidationError(f"parts[{index}].{member} must be a string")
        out[member] = value
        for opt in ("mediaType", "filename"):
            if isinstance(part.get(opt), str):
                out[opt] = part[opt]
    if isinstance(part.get("metadata"), dict):
        out["metadata"] = part["metadata"]
    return out


#: Upper bound on identifier strings in an inbound Message (``messageId``,
#: ``contextId``, ``taskId``, ``extensions`` / ``referenceTaskIds`` entries).
#: Real ids are UUIDs or URIs; the cap keeps attacker-sized ids out of the
#: task store and of anything echoed back.
MAX_ID_LENGTH = 256
#: Upper bound on the number of ``extensions`` / ``referenceTaskIds`` entries.
MAX_ID_LIST = 32


def _check_id(value: str, what: str) -> None:
    if len(value) > MAX_ID_LENGTH:
        raise A2AValidationError(f"{what} is too long ({len(value)} > {MAX_ID_LENGTH} chars)")


def validate_message(msg: Any, *, max_parts: int = 32) -> Dict[str, Any]:
    """Validate an inbound Message (1.0 or v0.3 shape).

    Returns a normalized **copy** in the 1.0 shape (1.0 role name, no ``kind``
    keys, v0.3 file parts mapped to ``raw``/``url``). Raises
    ``A2AValidationError`` (code ``ERR_INVALID_PARAMS``) on invalid input,
    including identifier strings longer than ``MAX_ID_LENGTH``.
    """
    if not isinstance(msg, dict):
        raise A2AValidationError("message must be an object")
    message_id = msg.get("messageId")
    if not isinstance(message_id, str) or not message_id:
        raise A2AValidationError("message.messageId must be a non-empty string")
    _check_id(message_id, "message.messageId")
    role = normalize_role(msg.get("role"))
    parts = msg.get("parts")
    if not isinstance(parts, list) or not parts:
        raise A2AValidationError("message.parts must be a non-empty list")
    if len(parts) > int(max_parts):
        raise A2AValidationError(f"too many parts ({len(parts)} > {int(max_parts)})")

    out: Dict[str, Any] = {
        "messageId": message_id,
        "role": role,
        "parts": [_normalize_part(p, i) for i, p in enumerate(parts)],
    }
    for key in ("contextId", "taskId"):
        val = msg.get(key)
        if val is not None:
            if not isinstance(val, str):
                raise A2AValidationError(f"message.{key} must be a string")
            _check_id(val, f"message.{key}")
            out[key] = val
    meta = msg.get("metadata")
    if meta is not None:
        if not isinstance(meta, dict):
            raise A2AValidationError("message.metadata must be an object")
        out["metadata"] = meta
    for key in ("extensions", "referenceTaskIds"):
        val = msg.get(key)
        if val is not None:
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise A2AValidationError(f"message.{key} must be a list of strings")
            if len(val) > MAX_ID_LIST:
                raise A2AValidationError(f"message.{key} has too many entries ({len(val)} > {MAX_ID_LIST})")
            for x in val:
                _check_id(x, f"message.{key} entry")
            out[key] = list(val)
    return out
