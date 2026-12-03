"""Shared inbox handling for the webhook transports (stdlib and FastAPI).

Both ``WebhookHandler`` (http.server) and ``FastAPIWebhookServer`` accept
POSTs on ``/beacon/inbox``. This module holds the parts that must behave the
same in both: request limits, payload parsing, per-envelope verification, and
the shape of the records appended to ``inbox.jsonl``.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

from ..codec import decode_envelopes, verify_envelope
from ..guard import check_envelope_window
from ..inbox import _learn_key_from_envelope, load_known_keys, save_known_keys
from ..storage import append_jsonl

MAX_BODY_SIZE = 1_048_576  # 1 MB
MAX_ENVELOPES_PER_REQUEST = 64


class InboxRequestError(Exception):
    """A request the inbox rejects outright, before any envelope is stored."""

    def __init__(self, status: int, error: str, **extra: Any) -> None:
        super().__init__(error)
        self.status = status
        self.error = error
        self.extra = extra

    def payload(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"ok": False, "error": self.error}
        data.update(self.extra)
        return data


def parse_envelopes(
    text: str, *, max_envelopes: int = MAX_ENVELOPES_PER_REQUEST
) -> List[Any]:
    """Extract candidate envelopes from a request body.

    Accepts a single JSON envelope, a ``{"text": "..."}`` wrapper with embedded
    envelopes, a JSON list of envelopes, or raw text with embedded envelopes.
    List items are returned as-is (non-dicts are reported per item later).

    Raises ``InboxRequestError`` for a non-string ``text`` field (400) or when
    the request carries more than ``max_envelopes`` envelopes (413).
    """
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        envelopes: List[Any] = decode_envelopes(text)
    else:
        if isinstance(data, dict) and "kind" in data:
            envelopes = [data]
        elif isinstance(data, dict) and "text" in data:
            if not isinstance(data["text"], str):
                raise InboxRequestError(400, "Invalid 'text' field: must be string")
            envelopes = decode_envelopes(data["text"])
        elif isinstance(data, list):
            envelopes = data
        else:
            envelopes = decode_envelopes(text)

    if len(envelopes) > max_envelopes:
        raise InboxRequestError(
            413,
            "too_many_envelopes",
            max_envelopes=max_envelopes,
        )
    return envelopes


def inbox_record(env: Dict[str, Any], *, platform: str, sender: str) -> Dict[str, Any]:
    """Build the ``inbox.jsonl`` record for one accepted envelope.

    The record carries only that envelope: ``text`` is the envelope's own JSON
    (same convention as the relay transport), never the whole request body, so
    the bytes written per request stay proportional to the request size.
    """
    return {
        "platform": platform,
        "from": sender,
        "received_at": time.time(),
        "text": json.dumps(env, sort_keys=True),
        "envelopes": [env],
    }


def store_envelopes(
    envelopes: List[Any], *, platform: str, sender: str
) -> Tuple[int, List[Dict[str, Any]]]:
    """Verify each envelope, append accepted ones to the inbox.

    Returns ``(accepted_count, per_envelope_results)``.
    """
    known_keys = load_known_keys()
    results: List[Dict[str, Any]] = []
    accepted = 0

    for env in envelopes:
        if not isinstance(env, dict):
            results.append(
                {
                    "nonce": "",
                    "kind": "",
                    "verified": False,
                    "accepted": False,
                    "reason": "invalid_envelope",
                }
            )
            continue

        _learn_key_from_envelope(env, known_keys)
        verified: Optional[bool] = verify_envelope(env, known_keys=known_keys)

        accepted_env = False
        reason = "ok"

        # Any present, non-None sig means "signed": a malformed falsy sig
        # ([], 0, "") must be rejected, not treated as legacy unsigned.
        if env.get("sig") is not None:
            # Signed envelopes must be verifiable before any nonce/time checks.
            if verified is False:
                reason = "signature_invalid"
            elif verified is None:
                reason = "signature_unverifiable"
            else:
                ok, reason = check_envelope_window(env)
                accepted_env = ok
        else:
            # Legacy unsigned envelopes are still accepted for backward compatibility.
            accepted_env = True
            reason = "legacy_unsigned"

        if accepted_env:
            append_jsonl("inbox.jsonl", inbox_record(env, platform=platform, sender=sender))
            accepted += 1

        results.append(
            {
                "nonce": str(env.get("nonce") or ""),
                "kind": str(env.get("kind") or ""),
                "verified": verified,
                "accepted": accepted_env,
                "reason": reason,
            }
        )

    save_known_keys(known_keys)
    return accepted, results
