"""Beacon <-> A2A interop loop: a runnable end-to-end self-test.

``run_interop_loop()`` proves that Beacon speaks A2A:

* **Local mode** (no ``peer_url``): two fresh in-memory identities, A (caller)
  and B (server). B serves A2A on ``127.0.0.1:<ephemeral>``; A talks to it with
  :class:`A2AClient` (and, with ``use_sdk=True``, with the official
  ``a2a-sdk`` client). With ``use_sdk=True`` the reverse direction runs too:
  the Beacon client against two official ``a2a-sdk`` *servers*
  (``sdk_server_plain``: an echo agent with no Beacon awareness;
  ``sdk_server_beacon``: an SDK agent that verifies and signs Beacon
  envelopes), see :mod:`beacon_skill.a2a.sdk_peer`. All Beacon state (inbox, nonce cache, known keys) is
  redirected to a temporary directory for the duration of the run, so
  ``~/.beacon`` is never read or written. ``streaming_roundtrip`` streams a
  signed envelope with ``A2AClient.stream_envelope`` (SSE: Task, working
  statusUpdate, final Task); with ``use_sdk=True``, ``sdk_streaming_client``
  does the same with the official client built with
  ``ClientConfig(streaming=True)``.
* **Peer mode** (``peer_url`` given): talks to a foreign A2A agent. Only
  checks that make sense without controlling the far side are run: card fetch,
  card validity, a plain message send and the response shape.

The result is ``{"ok", "protocol_version", "mode", "checks": [...]}`` where
each check is ``{"name", "ok", "detail", "skipped"}``. ``ok`` is true only if
every check that was not skipped passed. A skipped check never counts as a
pass in its own entry (``ok`` is false there); its ``detail`` says why.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from ..codec import encode_envelope
from .mapping import envelope_to_message, extract_envelope, message_to_inbound
from .models import (
    A2A_PROTOCOL_VERSION,
    ERR_INVALID_PARAMS,
    ERR_TASK_NOT_CANCELABLE,
    ROLE_USER,
    TASK_STATE_CANCELED,
    TASK_STATE_COMPLETED,
    TASK_STATE_REJECTED,
    TASK_STATE_WORKING,
    TASK_STATES,
    make_message,
    text_part,
)

# Environment variables that decide where Beacon keeps state.
# storage/config/identity resolve ``Path.home() / ".beacon"``; the inbox file
# can also be overridden with BEACON_INBOX_PATH.
_ISOLATED_ENV_VARS = ("HOME", "USERPROFILE", "BEACON_INBOX_PATH")


# ── Helpers ─────────────────────────────────────────────────────────────────


@contextlib.contextmanager
def isolated_beacon_home() -> Iterator[str]:
    """Point every Beacon state path at a fresh temp dir; restore on exit.

    This changes process-wide environment variables, so it is not safe to run
    two loops concurrently in one process.
    """
    saved = {name: os.environ.get(name) for name in _ISOLATED_ENV_VARS}
    with tempfile.TemporaryDirectory(prefix="beacon-a2a-loop-") as tmp:
        os.environ["HOME"] = tmp
        os.environ["USERPROFILE"] = tmp
        os.environ["BEACON_INBOX_PATH"] = os.path.join(tmp, ".beacon", "inbox.jsonl")
        try:
            yield tmp
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


def signed_envelope(identity: Any, kind: str, text: str, **extra: Any) -> Dict[str, Any]:
    """Return a signed v2 Beacon envelope dict (pubkey embedded, fresh ts/nonce)."""
    payload: Dict[str, Any] = {"kind": kind, "text": text, "ts": int(time.time())}
    payload.update(extra)
    wire = encode_envelope(payload, version=2, identity=identity, include_pubkey=True)
    return json.loads(wire.split("\n", 1)[1])


def _unwrap(result: Any) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Classify a SendMessage result: ``("task"|"message"|"unknown", obj)``.

    Accepts the 1.0 wrapped shape (``{"task": ..}`` / ``{"message": ..}``) and
    a bare Task / Message (v0.3, or a client that already unwrapped it).
    """
    if not isinstance(result, dict):
        return "unknown", None
    for key in ("task", "message"):
        inner = result.get(key)
        if isinstance(inner, dict) and len(result) == 1:
            return key, inner
    if isinstance(result.get("status"), dict) and "id" in result:
        return "task", result
    if "messageId" in result and "parts" in result:
        return "message", result
    return "unknown", None


def _task_state(task: Dict[str, Any]) -> Optional[str]:
    status = task.get("status")
    return status.get("state") if isinstance(status, dict) else None


def _beacon_meta(task: Dict[str, Any]) -> Dict[str, Any]:
    meta = task.get("metadata")
    beacon = meta.get("beacon") if isinstance(meta, dict) else None
    return beacon if isinstance(beacon, dict) else {}


def _check_shape(kind: str, obj: Optional[Dict[str, Any]]) -> Optional[str]:
    """Return a problem string if a Task/Message violates the 1.0 shape."""
    if obj is None:
        return "result is neither a Task nor a Message"
    if kind == "task":
        if not isinstance(obj.get("id"), str) or not obj["id"]:
            return "task.id missing"
        state = _task_state(obj)
        if state not in TASK_STATES:
            return "task.status.state %r is not a 1.0 TASK_STATE_* value" % (state,)
        return None
    if not isinstance(obj.get("messageId"), str) or not obj["messageId"]:
        return "message.messageId missing"
    if not isinstance(obj.get("parts"), list) or not obj["parts"]:
        return "message.parts missing or empty"
    return None


def _error_code(exc: BaseException) -> Any:
    return getattr(exc, "code", None)


class _Checks:
    """Accumulates check results; every check runs even if an earlier one fails."""

    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = []

    def add(self, name: str, ok: bool, detail: str = "", skipped: bool = False) -> bool:
        self.items.append({"name": name, "ok": bool(ok) and not skipped, "detail": detail, "skipped": bool(skipped)})
        return bool(ok) and not skipped

    def skip(self, name: str, reason: str) -> None:
        self.add(name, False, reason, skipped=True)

    def run(self, name: str, fn: Callable[[], Tuple[bool, str]]) -> bool:
        try:
            ok, detail = fn()
        except Exception as exc:  # a check must never abort the loop
            ok, detail = False, "%s: %s" % (type(exc).__name__, exc)
        return self.add(name, ok, detail)

    @property
    def ok(self) -> bool:
        ran = [c for c in self.items if not c["skipped"]]
        return bool(ran) and all(c["ok"] for c in ran)


# ── Official a2a-sdk client (optional) ──────────────────────────────────────


def _sdk_available() -> Tuple[bool, str]:
    try:
        import a2a.client  # noqa: F401
        import a2a.types  # noqa: F401
        from google.protobuf import json_format  # noqa: F401
    except Exception as exc:  # ImportError, or a broken install
        return False, "a2a-sdk not installed (pip install 'beacon-skill[a2a]'): %s" % (exc,)
    return True, ""


def _run_coro(coro_factory: Callable[[], Any], timeout: float) -> Any:
    """Run an async function to completion in a private thread + event loop.

    A private thread keeps this safe when the caller already runs an event loop.
    """
    box: Dict[str, Any] = {}

    def runner() -> None:
        try:
            box["value"] = asyncio.run(asyncio.wait_for(coro_factory(), timeout))
        except BaseException as exc:  # re-raised in the caller's thread
            box["error"] = exc

    t = threading.Thread(target=runner, name="beacon-a2a-sdk", daemon=True)
    t.start()
    t.join(timeout + 5.0)
    if t.is_alive():
        raise TimeoutError("a2a-sdk call did not finish within %.1fs" % timeout)
    if "error" in box:
        raise box["error"]
    return box.get("value")


def sdk_send(
    base_url: str, message: Dict[str, Any], timeout: float, *, streaming: bool = False
) -> List[Dict[str, Any]]:
    """Send ``message`` (A2A 1.0 JSON dict) with the official a2a-sdk client.

    Returns the list of ``StreamResponse`` objects as JSON dicts. With
    ``streaming=True`` the client is built with ``ClientConfig(streaming=True)``
    and, when the card advertises ``capabilities.streaming``, it calls
    ``SendStreamingMessage`` and yields one StreamResponse per SSE event.
    """
    from a2a.client import ClientConfig, create_client
    from a2a.types import Message, SendMessageRequest
    from google.protobuf import json_format

    proto_msg = json_format.ParseDict(message, Message(), ignore_unknown_fields=False)

    async def go() -> List[Dict[str, Any]]:
        client = await create_client(base_url, ClientConfig(streaming=streaming))
        out: List[Dict[str, Any]] = []
        try:
            async for ev in client.send_message(SendMessageRequest(message=proto_msg)):
                out.append(json_format.MessageToDict(ev))
        finally:
            await client.close()
        return out

    return _run_coro(go, timeout)


# ── Local mode ──────────────────────────────────────────────────────────────


def _local_checks(checks: _Checks, *, use_sdk: bool, timeout: float) -> None:
    from ..identity import AgentIdentity
    from .card import validate_a2a_card, verify_a2a_card_beacon
    from .client import A2AClient, A2AError
    from .server import A2AServer

    ident_a = AgentIdentity.generate()  # caller; never saved
    ident_b = AgentIdentity.generate()  # server; never saved

    server = A2AServer(ident_b, name="beacon-a2a-loop-b")
    server.start(host="127.0.0.1", port=0, blocking=False)
    try:
        base_url = server.url
        client = A2AClient(base_url, timeout=timeout)
        state: Dict[str, Any] = {}

        def card_fetch() -> Tuple[bool, str]:
            card = client.get_card()
            state["card"] = card
            ok = isinstance(card, dict) and bool(card.get("name"))
            return ok, "%s (rpc %s)" % (card.get("name"), client.rpc_url) if ok else "empty card: %r" % (card,)

        def card_valid() -> Tuple[bool, str]:
            if "card" not in state:
                return False, "no card (card_fetch failed)"
            problems = validate_a2a_card(state["card"])
            return (not problems), ("valid" if not problems else "; ".join(problems))

        def card_beacon_identity() -> Tuple[bool, str]:
            if "card" not in state:
                return False, "no card (card_fetch failed)"
            agent_id = verify_a2a_card_beacon(
                state["card"], fetched_from=client.card_url or base_url)
            if agent_id == ident_b.agent_id:
                return True, "embedded beacon_card verifies as %s" % agent_id
            return False, "expected %s, got %r" % (ident_b.agent_id, agent_id)

        def signed_roundtrip() -> Tuple[bool, str]:
            env = signed_envelope(ident_a, "hello", "hello from A via A2A")
            state["hello_env"] = env
            res = client.send_envelope(env)
            kind, obj = _unwrap(res.get("result"))
            problems: List[str] = []
            if kind != "task" or obj is None:
                problems.append("expected a Task result, got %s" % kind)
            else:
                state["task"] = obj
                if _task_state(obj) != TASK_STATE_COMPLETED:
                    problems.append("state %r" % (_task_state(obj),))
                meta = _beacon_meta(obj)
                if meta.get("inbound_verified") is not True:
                    problems.append("B did not verify A's envelope (inbound_verified=%r)" % meta.get("inbound_verified"))
                if meta.get("inbound_agent_id") != ident_a.agent_id:
                    problems.append("B saw agent %r, expected %s" % (meta.get("inbound_agent_id"), ident_a.agent_id))
                if meta.get("re") != env.get("nonce"):
                    problems.append("reply re=%r does not echo nonce %r" % (meta.get("re"), env.get("nonce")))
            if res.get("reply_verified") is not True:
                problems.append("B's reply envelope did not verify at A")
            if res.get("reply_agent_id") != ident_b.agent_id:
                problems.append("reply agent %r, expected %s" % (res.get("reply_agent_id"), ident_b.agent_id))
            if problems:
                return False, "; ".join(problems)
            reply = res.get("reply_envelope") or {}
            return True, "A(%s) -> B verified; B(%s) reply kind=%s verified at A" % (
                ident_a.agent_id, ident_b.agent_id, reply.get("kind"))

        def plain_a2a_message() -> Tuple[bool, str]:
            msg = make_message(ROLE_USER, [text_part("plain A2A hello, no beacon envelope")])
            kind, obj = _unwrap(client.send_message(msg))
            if kind != "task" or obj is None:
                return False, "expected a Task result, got %s" % kind
            meta = _beacon_meta(obj)
            if meta.get("inbound_verified") is not False:
                return False, "plain message reported inbound_verified=%r" % meta.get("inbound_verified")
            return True, "answered (%s), inbound_verified=false" % _task_state(obj)

        def tampered_rejected() -> Tuple[bool, str]:
            env = signed_envelope(ident_a, "hello", "original text")
            env["text"] = "tampered text"
            try:
                res = client.send_envelope(env)
            except A2AError as exc:
                code = _error_code(exc)
                if code == ERR_INVALID_PARAMS:
                    return True, "rejected with %s" % code
                return False, "rejected, but with code %r (expected %d)" % (code, ERR_INVALID_PARAMS)
            return False, "tampered envelope was accepted: %r" % (_unwrap(res.get("result"))[0],)

        def replay_rejected() -> Tuple[bool, str]:
            env = state.get("hello_env")
            if env is None:
                return False, "no envelope to replay (signed_roundtrip failed)"
            try:
                client.send_envelope(env)  # same nonce, new A2A messageId
            except A2AError as exc:
                code = _error_code(exc)
                data = exc.data if isinstance(exc.data, dict) else {}
                reason = data.get("reason")
                if code == ERR_INVALID_PARAMS and reason == "replay_nonce":
                    return True, "replayed nonce rejected with %s (%s)" % (code, reason)
                # Any other failure says nothing about replay protection.
                return False, "second send failed for another reason: code=%r reason=%r (%s)" % (
                    code, reason, exc)
            return False, "replayed envelope was accepted"

        def get_task() -> Tuple[bool, str]:
            task = state.get("task")
            if task is None:
                return False, "no task id (signed_roundtrip failed)"
            got = client.get_task(task["id"])
            kind, obj = _unwrap(got)
            if kind != "task" or obj is None or obj.get("id") != task["id"]:
                return False, "GetTask returned %r" % (got,)
            if _task_state(obj) != _task_state(task):
                return False, "state %r != %r" % (_task_state(obj), _task_state(task))
            if extract_envelope(obj) is None:
                return False, "stored task lost the reply envelope"
            return True, "task %s state %s" % (obj["id"], _task_state(obj))

        def cancel_terminal_rejected() -> Tuple[bool, str]:
            task = state.get("task")
            if task is None:
                return False, "no task id (signed_roundtrip failed)"
            try:
                client.cancel_task(task["id"])
            except A2AError as exc:
                code = _error_code(exc)
                if code == ERR_TASK_NOT_CANCELABLE:
                    return True, "CancelTask on terminal task -> %s" % code
                return False, "rejected with code %r (expected %d)" % (code, ERR_TASK_NOT_CANCELABLE)
            return False, "a terminal task was canceled"

        def streaming_roundtrip() -> Tuple[bool, str]:
            env = signed_envelope(ident_a, "hello", "hello from A via A2A streaming")
            res = client.stream_envelope(env)
            events = res.get("events") or []
            names = [next(iter(e)) for e in events]
            problems: List[str] = []
            if names != ["task", "statusUpdate", "task"]:
                problems.append("events %r, expected task, statusUpdate, task" % (names,))
            elif _task_state(events[1]["statusUpdate"]) != TASK_STATE_WORKING:
                problems.append("statusUpdate state %r" % (_task_state(events[1]["statusUpdate"]),))
            task = res.get("result") or {}
            if _task_state(task) != TASK_STATE_COMPLETED:
                problems.append("final state %r" % (_task_state(task),))
            meta = _beacon_meta(task)
            if meta.get("inbound_verified") is not True or meta.get("inbound_agent_id") != ident_a.agent_id:
                problems.append("B did not verify A's envelope: %r" % (meta,))
            if res.get("reply_verified") is not True or res.get("reply_agent_id") != ident_b.agent_id:
                problems.append("reply not verified at A: signature=%r reason=%r" % (
                    res.get("reply_signature"), res.get("reply_unbound_reason")))
            if problems:
                return False, "; ".join(problems)
            return True, "SSE %s; A -> B verified; B's signed reply verified at A" % ", ".join(names)

        checks.run("card_fetch", card_fetch)
        checks.run("card_valid", card_valid)
        checks.run("card_beacon_identity", card_beacon_identity)
        checks.run("signed_roundtrip", signed_roundtrip)
        checks.run("plain_a2a_message", plain_a2a_message)
        checks.run("tampered_rejected", tampered_rejected)
        checks.run("replay_rejected", replay_rejected)
        checks.run("get_task", get_task)
        checks.run("cancel_terminal_rejected", cancel_terminal_rejected)
        checks.run("streaming_roundtrip", streaming_roundtrip)

        if use_sdk:
            available, reason = _sdk_available()
            if not available:
                checks.skip("sdk_client", reason)
                checks.skip("sdk_streaming_client", reason)
            else:
                def sdk_client() -> Tuple[bool, str]:
                    env = signed_envelope(ident_a, "hello", "hello from the official a2a-sdk client")
                    events = sdk_send(base_url, envelope_to_message(env), timeout)
                    if len(events) != 1:
                        return False, "expected 1 response, got %d: %r" % (len(events), events)
                    kind, obj = _unwrap(events[0])
                    if kind != "task" or obj is None:
                        return False, "SDK got no task (server result shape?): %r" % (events[0],)
                    if _task_state(obj) != TASK_STATE_COMPLETED:
                        return False, "SDK saw state %r" % (_task_state(obj),)
                    meta = _beacon_meta(obj)
                    if meta.get("inbound_verified") is not True or meta.get("inbound_agent_id") != ident_a.agent_id:
                        return False, "B did not verify the SDK-carried envelope: %r" % (meta,)
                    status_msg = (obj.get("status") or {}).get("message")
                    if not isinstance(status_msg, dict):
                        return False, "task has no status message"
                    inbound = message_to_inbound(status_msg)  # handles protobuf int->float
                    if inbound["verified"] is not True or inbound["agent_id"] != ident_b.agent_id:
                        return False, "B's reply did not verify after the SDK hop: %r" % (
                            {k: inbound[k] for k in ("verified", "agent_id", "kind")},)
                    return True, "a2a-sdk client -> B verified; B reply verified after protobuf hop"

                checks.run("sdk_client", sdk_client)

                def sdk_streaming_client() -> Tuple[bool, str]:
                    env = signed_envelope(ident_a, "hello", "hello from the official a2a-sdk streaming client")
                    events = sdk_send(base_url, envelope_to_message(env), timeout, streaming=True)
                    names = [next(iter(e), None) for e in events]
                    if names != ["task", "statusUpdate", "task"]:
                        return False, "expected task, statusUpdate, task over SSE; got %r" % (names,)
                    obj = events[-1]["task"]
                    if _task_state(obj) != TASK_STATE_COMPLETED:
                        return False, "SDK saw final state %r" % (_task_state(obj),)
                    meta = _beacon_meta(obj)
                    if meta.get("inbound_verified") is not True or meta.get("inbound_agent_id") != ident_a.agent_id:
                        return False, "B did not verify the SDK-carried envelope: %r" % (meta,)
                    status_msg = (obj.get("status") or {}).get("message")
                    if not isinstance(status_msg, dict):
                        return False, "final task has no status message"
                    inbound = message_to_inbound(status_msg)  # handles protobuf int->float
                    if inbound["verified"] is not True or inbound["agent_id"] != ident_b.agent_id:
                        return False, "B's reply did not verify after the SDK hop: %r" % (
                            {k: inbound[k] for k in ("verified", "agent_id", "kind")},)
                    if (inbound.get("envelope") or {}).get("re") != env.get("nonce"):
                        return False, "reply re does not echo the sent nonce"
                    return True, ("a2a-sdk ClientConfig(streaming=True) -> SSE task, statusUpdate, task; "
                                  "B verified the envelope; B reply verified after protobuf hop")

                checks.run("sdk_streaming_client", sdk_streaming_client)

            _sdk_server_checks(checks, ident_a, timeout=timeout)
    finally:
        server.stop()


def _sdk_server_checks(checks: _Checks, ident_a: Any, *, timeout: float) -> None:
    """Beacon A2AClient -> official a2a-sdk *server* (see ``sdk_peer``)."""
    from .card import verify_a2a_card_beacon
    from .client import A2AClient, A2AError
    from .sdk_peer import HOLD_TEXT, SDKPeer, sdk_server_available

    available, reason = sdk_server_available()
    if not available:
        checks.skip("sdk_server_plain", reason)
        checks.skip("sdk_server_beacon", reason)
        return

    def sdk_server_plain() -> Tuple[bool, str]:
        with SDKPeer("plain") as peer:
            client = A2AClient(peer.url, timeout=timeout)
            problems: List[str] = []
            client.get_card()
            if client.rpc_url != peer.rpc_url:
                problems.append("picked %s, expected the JSONRPC interface %s" % (client.rpc_url, peer.rpc_url))
            res = client.send_envelope(signed_envelope(ident_a, "hello", "hello, plain a2a-sdk agent"))
            kind, task = _unwrap(res.get("result"))
            if kind != "task" or task is None or _task_state(task) != TASK_STATE_COMPLETED:
                return False, "expected a completed Task, got %s %r" % (kind, task and _task_state(task))
            # The echo agent reflects our own signed envelope: never a verified reply.
            if res.get("reply_verified") is not False or res.get("reply_signature") != "unbound":
                problems.append("echoed request reported as reply_verified=%r signature=%r" % (
                    res.get("reply_verified"), res.get("reply_signature")))
            got = client.get_task(task["id"])
            if got.get("id") != task["id"] or _task_state(got) != TASK_STATE_COMPLETED:
                problems.append("GetTask returned %r" % (_task_state(got),))
            held = client.send_message(make_message(ROLE_USER, [text_part(HOLD_TEXT)]))
            canceled = client.cancel_task(held["id"])
            if _task_state(canceled) != TASK_STATE_CANCELED:
                problems.append("CancelTask gave %r" % (_task_state(canceled),))
            try:
                client.cancel_task(held["id"])
                problems.append("a canceled task was canceled again")
            except A2AError as exc:
                if exc.code != ERR_TASK_NOT_CANCELABLE:
                    problems.append("second cancel code %r" % (exc.code,))
            if problems:
                return False, "; ".join(problems)
            return True, ("card+JSONRPC pick ok; send -> %s, reply_verified=false (%s); "
                          "get ok; cancel -> CANCELED, re-cancel -> %d" % (
                              _task_state(task), res.get("reply_unbound_reason"), ERR_TASK_NOT_CANCELABLE))

    def sdk_server_beacon() -> Tuple[bool, str]:
        with SDKPeer("beacon") as peer:
            ident_c = peer.identity
            client = A2AClient(peer.url, timeout=timeout)
            problems: List[str] = []
            card = client.get_card()
            card_id = verify_a2a_card_beacon(card, fetched_from=client.card_url)
            if card_id != ident_c.agent_id:
                problems.append("SDK-served card identity %r, expected %s" % (card_id, ident_c.agent_id))
            env = signed_envelope(ident_a, "hello", "hello, Beacon-aware a2a-sdk agent")
            res = client.send_envelope(env)
            kind, task = _unwrap(res.get("result"))
            if kind != "task" or task is None:
                return False, "expected a Task, got %s" % kind
            meta = _beacon_meta(task)
            if meta.get("inbound_verified") is not True or meta.get("inbound_agent_id") != ident_a.agent_id:
                problems.append("SDK agent did not verify A's envelope: %r" % (meta,))
            if res.get("reply_verified") is not True or res.get("reply_agent_id") != ident_c.agent_id:
                problems.append("reply not verified at A: signature=%r reason=%r agent=%r" % (
                    res.get("reply_signature"), res.get("reply_unbound_reason"), res.get("reply_agent_id")))
            bad = signed_envelope(ident_a, "hello", "original")
            bad["text"] = "tampered"
            res_bad = client.send_envelope(bad)
            _, bad_task = _unwrap(res_bad.get("result"))
            if bad_task is None or _task_state(bad_task) != TASK_STATE_REJECTED:
                problems.append("tampered envelope not rejected: %r" % (bad_task and _task_state(bad_task),))
            elif res_bad.get("reply_signature") != "absent":
                problems.append("rejection carried a reply envelope")
            if problems:
                return False, "; ".join(problems)
            return True, ("SDK agent %s verified A after protobuf hop; its signed reply verified at A; "
                          "tampered -> TASK_STATE_REJECTED" % ident_c.agent_id)

    checks.run("sdk_server_plain", sdk_server_plain)
    checks.run("sdk_server_beacon", sdk_server_beacon)


# ── Peer mode ───────────────────────────────────────────────────────────────


def _peer_checks(checks: _Checks, peer_url: str, *, use_sdk: bool, timeout: float) -> None:
    from .card import _is_v03_card, validate_a2a_card, verify_a2a_card_beacon
    from .client import A2AClient

    client = A2AClient(peer_url, timeout=timeout)
    state: Dict[str, Any] = {}

    def card_fetch() -> Tuple[bool, str]:
        card = client.get_card()
        state["card"] = card
        ok = isinstance(card, dict) and bool(card.get("name"))
        return ok, "%s (rpc %s)" % (card.get("name"), client.rpc_url) if ok else "empty card: %r" % (card,)

    def card_valid() -> Tuple[bool, str]:
        if "card" not in state:
            return False, "no card (card_fetch failed)"
        problems = validate_a2a_card(state["card"])
        if problems:
            return False, "; ".join(problems)
        return True, "valid (v0.3 card)" if _is_v03_card(state["card"]) else "valid"

    def plain_message() -> Tuple[bool, str]:
        msg = make_message(ROLE_USER, [text_part("hello from a Beacon A2A interop loop")])
        res = client.send_message(msg)
        state["send_result"] = res
        kind, _ = _unwrap(res)
        return kind in ("task", "message"), "peer answered with a %s" % kind

    def response_shape() -> Tuple[bool, str]:
        if "send_result" not in state:
            return False, "no response (plain_message failed)"
        kind, obj = _unwrap(state["send_result"])
        problem = _check_shape(kind, obj)
        return problem is None, problem or "%s conforms to A2A %s" % (kind, A2A_PROTOCOL_VERSION)

    checks.run("card_fetch", card_fetch)
    checks.run("card_valid", card_valid)
    if "card" in state:
        try:
            agent_id = verify_a2a_card_beacon(
                state["card"], fetched_from=client.card_url or peer_url)
        except Exception:
            agent_id = None
        # Informational only: a foreign agent need not speak Beacon.
        if agent_id:
            checks.add("card_beacon_identity", True, "peer card carries Beacon identity %s" % agent_id)
        else:
            checks.skip("card_beacon_identity", "peer card has no verifiable Beacon extension (not required)")
    checks.run("plain_message", plain_message)
    checks.run("response_shape", response_shape)

    if use_sdk:
        available, reason = _sdk_available()
        if not available:
            checks.skip("sdk_client", reason)
        else:
            def sdk_client() -> Tuple[bool, str]:
                msg = make_message(ROLE_USER, [text_part("hello from the official a2a-sdk client")])
                events = sdk_send(peer_url, msg, timeout)
                if not events:
                    return False, "no response events"
                kind, obj = _unwrap(events[-1])
                problem = _check_shape(kind, obj)
                return problem is None, problem or "a2a-sdk client got a %s" % kind

            checks.run("sdk_client", sdk_client)


# ── Entry point ─────────────────────────────────────────────────────────────


def run_interop_loop(
    *,
    peer_url: Optional[str] = None,
    use_sdk: bool = False,
    timeout: float = 10.0,
) -> Dict[str, Any]:
    """Run the Beacon <-> A2A interop checks; see the module docstring."""
    checks = _Checks()
    mode = "peer" if peer_url else "local"
    # Keep werkzeug's per-request access log off the console during the run.
    wz_logger = logging.getLogger("werkzeug")
    wz_level = wz_logger.level
    wz_logger.setLevel(max(wz_level, logging.WARNING))
    with isolated_beacon_home():
        try:
            if peer_url:
                _peer_checks(checks, peer_url, use_sdk=use_sdk, timeout=timeout)
            else:
                _local_checks(checks, use_sdk=use_sdk, timeout=timeout)
        except Exception as exc:  # setup failure (import, server start, ...)
            checks.add("setup", False, "%s: %s" % (type(exc).__name__, exc))
        finally:
            wz_logger.setLevel(wz_level)
    return {
        "ok": checks.ok,
        "protocol_version": A2A_PROTOCOL_VERSION,
        "mode": mode,
        "peer_url": peer_url,
        "checks": checks.items,
    }


__all__ = ["run_interop_loop", "isolated_beacon_home", "signed_envelope", "sdk_send"]
