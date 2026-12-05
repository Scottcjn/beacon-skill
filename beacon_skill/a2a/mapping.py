"""Beacon envelope <-> A2A Message / Task mapping.

A signed Beacon envelope rides inside an A2A Message as a ``data`` part
``{"beacon_envelope": <envelope verbatim>}`` with media type
``BEACON_ENVELOPE_MEDIA_TYPE``. Verification always goes through
``codec.verify_envelope``; nothing here signs on behalf of anyone.

Protobuf hazard (SPEC_NOTES §7): an envelope that passed through the official
a2a-sdk has every integer turned into a float (``1733420000`` ->
``1733420000.0``), which changes Beacon's canonical JSON and breaks the
signature. ``message_to_inbound`` therefore verifies the envelope as received
first and, only if that fails, once more after turning integral floats
(``|x| <= 2**53``) back into ints. Both attempts are real Ed25519 checks, so a
tampered envelope still fails.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, Optional

from .. import codec
from .models import (
    BEACON_ENVELOPE_MEDIA_TYPE,
    BEACON_EXTENSION_URI,
    ERR_INVALID_PARAMS,
    ROLE_AGENT,
    ROLE_USER,
    A2AValidationError,
    data_part,
    iter_parts,
    make_message,
    make_task,
    new_id,
    part_data,
    part_text,
    text_part,
)

ENVELOPE_KEY = "beacon_envelope"
_MAX_SAFE_INT = 2 ** 53
#: Deepest nesting accepted inside an inbound ``beacon_envelope``. Real
#: envelopes are a few levels deep; the cap keeps the recursive float
#: normalization and canonical-JSON signature check far from Python's
#: recursion limit, so hostile nesting is a clean JSON-RPC error, not a crash.
MAX_ENVELOPE_DEPTH = 64


def _envelope_text(envelope: Dict[str, Any]) -> str:
    text = envelope.get("text")
    if isinstance(text, str) and text:
        return text
    return f"[beacon:{envelope.get('kind', 'unknown')}] from {envelope.get('agent_id', 'unknown')}"


def envelope_to_message(
    envelope: Dict[str, Any],
    *,
    role: str = ROLE_USER,
    context_id: Optional[str] = None,
    task_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Wrap a Beacon envelope in an A2A Message (1.0 shape).

    Parts: a text part (the envelope's ``text`` or ``"[beacon:<kind>] from
    <agent_id>"``) and a data part carrying the envelope verbatim.
    """
    if not isinstance(envelope, dict):
        raise TypeError(f"envelope must be a dict, got {type(envelope).__name__}")
    env = copy.deepcopy(envelope)
    return make_message(
        role,
        [
            text_part(_envelope_text(env)),
            data_part({ENVELOPE_KEY: env}, BEACON_ENVELOPE_MEDIA_TYPE),
        ],
        context_id=context_id,
        task_id=task_id,
        metadata={
            "beacon": {
                "agent_id": env.get("agent_id"),
                "kind": env.get("kind"),
                "nonce": env.get("nonce"),
            }
        },
        extensions=[BEACON_EXTENSION_URI],
    )


def _envelope_in_parts(container: Any) -> Optional[Any]:
    for part in iter_parts(container):
        data = part_data(part)
        if data is not None and ENVELOPE_KEY in data:
            return data[ENVELOPE_KEY]
    return None


def _find_envelope(obj: Any) -> Optional[Any]:
    """Return the raw ``beacon_envelope`` value (any type) or None."""
    if not isinstance(obj, dict):
        return None
    # Message or Artifact.
    found = _envelope_in_parts(obj)
    if found is not None:
        return found
    # Task: status message first (the reply), then artifacts, then history.
    status = obj.get("status")
    if isinstance(status, dict):
        found = _envelope_in_parts(status.get("message"))
        if found is not None:
            return found
    for key in ("artifacts", "history"):
        items = obj.get(key)
        if isinstance(items, list):
            for item in items:
                found = _envelope_in_parts(item)
                if found is not None:
                    return found
    return None


def extract_envelope(msg_or_task_or_artifact: Any) -> Optional[Dict[str, Any]]:
    """Return the first ``beacon_envelope`` dict in a Message, Task or Artifact.

    Search order for a Task: ``status.message``, ``artifacts``, ``history``.
    """
    found = _find_envelope(msg_or_task_or_artifact)
    return found if isinstance(found, dict) else None


def _is_agent_role(msg: Any) -> bool:
    if not isinstance(msg, dict):
        return False
    role = msg.get("role")
    return role == ROLE_AGENT or role == "agent"


def extract_reply_envelope(result: Any) -> Optional[Dict[str, Any]]:
    """Return the agent's *reply* envelope from a SendMessage result, or None.

    Stricter than ``extract_envelope``: a reply can only come from a Task's
    ``status.message`` or from a Message result, and only when that message
    has the agent role. ``history`` and ``artifacts`` are never searched,
    because many A2A agents echo the caller's own (signed) request there.
    """
    if not isinstance(result, dict):
        return None
    if "status" in result:
        status = result.get("status")
        msg = status.get("message") if isinstance(status, dict) else None
    else:
        msg = result
    if not _is_agent_role(msg):
        return None
    found = _envelope_in_parts(msg)
    return found if isinstance(found, dict) else None


def _int_floats(value: Any) -> Any:
    """Recursively turn integral floats (|x| <= 2**53) back into ints."""
    if isinstance(value, float):
        if value.is_integer() and abs(value) <= _MAX_SAFE_INT:
            return int(value)
        return value
    if isinstance(value, dict):
        return {k: _int_floats(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_int_floats(v) for v in value]
    return value


def _verify(envelope: Dict[str, Any], known_keys: Any):
    """Return ``(result, envelope_used)``; result is True/False/None as codec.

    An envelope nested deeper than ``MAX_ENVELOPE_DEPTH`` is refused
    (``False``) without any recursive work.
    """
    if _too_deep(envelope, MAX_ENVELOPE_DEPTH):
        return False, envelope
    result = codec.verify_envelope(envelope, known_keys=known_keys)
    if result is True:
        return True, envelope
    if _has_float(envelope):
        normalized = _int_floats(envelope)
        retry = codec.verify_envelope(normalized, known_keys=known_keys)
        if retry is True:
            return True, normalized
    return result, envelope


def _has_float(value: Any) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, dict):
        return any(_has_float(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_float(v) for v in value)
    return False


def _too_deep(value: Any, limit: int) -> bool:
    """True if ``value`` nests dicts/lists more than ``limit`` levels (iterative)."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            children = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if depth > limit:
            return True
        stack.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))
    return False


def message_to_inbound(msg: Dict[str, Any], *, known_keys: Any = None) -> Dict[str, Any]:
    """Turn an inbound A2A Message into a Beacon inbound record.

    - Envelope present and signature valid: ``verified=True``.
    - Envelope present but signature invalid (``verify_envelope`` is False):
      raises ``A2AValidationError(ERR_INVALID_PARAMS)``; never downgraded.
    - Envelope present but unverifiable (unsigned, or no public key available):
      ``verified=False``; the claimed agent_id is reported as-is.
    - Envelope nested deeper than ``MAX_ENVELOPE_DEPTH``: raises
      ``A2AValidationError(ERR_INVALID_PARAMS)`` before any recursive work.
    - No envelope: ``verified=False``, ``kind="a2a_message"``, ``text`` is
      the joined A2A text parts.
    - Envelope present: ``text`` is the envelope's own ``text`` (``""`` if
      it has none); the A2A text parts, which the signature does not cover,
      are in ``unsigned_text``. ``verified`` covers only ``envelope`` fields.

    Freshness / replay (``guard.check_envelope_window``) is the caller's job.
    """
    if not isinstance(msg, dict):
        raise A2AValidationError("message must be an object", ERR_INVALID_PARAMS)

    parts_text = "\n".join(t for t in (part_text(p) for p in iter_parts(msg)) if t is not None)
    message_id = msg.get("messageId")
    context_id = msg.get("contextId")
    inbound: Dict[str, Any] = {
        "verified": False,
        "source": "a2a",
        "envelope": None,
        "agent_id": None,
        "kind": "a2a_message",
        "text": parts_text,
        "a2a_message_id": message_id if isinstance(message_id, str) else "",
        "context_id": context_id if isinstance(context_id, str) else None,
    }

    raw = _find_envelope(msg)
    if raw is None:
        return inbound
    if not isinstance(raw, dict):
        raise A2AValidationError("beacon_envelope must be an object", ERR_INVALID_PARAMS)
    if _too_deep(raw, MAX_ENVELOPE_DEPTH):
        raise A2AValidationError(
            f"beacon_envelope is nested more than {MAX_ENVELOPE_DEPTH} levels deep", ERR_INVALID_PARAMS
        )

    result, envelope = _verify(raw, known_keys)
    if result is False:
        raise A2AValidationError("beacon envelope signature verification failed", ERR_INVALID_PARAMS)

    agent_id = envelope.get("agent_id")
    kind = envelope.get("kind")
    text = envelope.get("text")
    # With an envelope present, ``text`` comes only from the envelope: the
    # A2A text parts are not covered by the signature (any hop can add or
    # change them), so they are exposed separately as ``unsigned_text`` and
    # never presented under the envelope's verified identity.
    inbound.update({
        "verified": result is True,
        "envelope": envelope,
        "agent_id": agent_id if isinstance(agent_id, str) and agent_id else None,
        "kind": kind if isinstance(kind, str) and kind else "unknown",
        "text": text if isinstance(text, str) else "",
        "unsigned_text": parts_text,
    })
    return inbound


def reply_task(
    inbound: Dict[str, Any],
    reply_envelope: Optional[Dict[str, Any]],
    *,
    state: str = "completed",
    text: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a Task answering ``inbound``.

    The status message (role agent) carries ``reply_envelope`` (already signed
    by the caller) when given; otherwise a text-only reply. ``state`` accepts
    1.0 or v0.3 names and is emitted in the 1.0 form.
    """
    task_id = new_id()
    context_id = inbound.get("context_id") or new_id()
    if reply_envelope is not None:
        message = envelope_to_message(
            reply_envelope, role=ROLE_AGENT, context_id=context_id, task_id=task_id
        )
        if text is not None:
            message["parts"][0] = text_part(text)
    else:
        message = make_message(
            ROLE_AGENT,
            [text_part(text if text is not None else "ack")],
            context_id=context_id,
            task_id=task_id,
        )
    metadata = {
        "beacon": {
            "inbound_verified": bool(inbound.get("verified")),
            "inbound_agent_id": inbound.get("agent_id"),
            "re": (inbound.get("envelope") or {}).get("nonce") or inbound.get("a2a_message_id"),
        }
    }
    return make_task(
        task_id=task_id,
        context_id=context_id,
        state=state,
        message=message,
        metadata=metadata,
    )
