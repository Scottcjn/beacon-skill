"""A2A server for a Beacon agent: Agent Card + JSON-RPC 2.0 endpoint.

``create_a2a_app`` returns a Flask app that serves:

- ``GET /.well-known/agent-card.json`` (and the legacy ``agent.json`` path):
  the A2A Agent Card built by ``card.generate_a2a_card``.
- ``POST /a2a``: JSON-RPC 2.0 with ``SendMessage``, ``GetTask`` and
  ``CancelTask`` (plus the v0.3 aliases ``message/send``, ``tasks/get``,
  ``tasks/cancel``, which are answered in the v0.3 shape).
- With ``streaming=True`` (the default): ``SendStreamingMessage`` (v0.3 alias
  ``message/stream``) answered as ``text/event-stream``. The send runs the
  exact ``SendMessage`` path first (validation, signature check, replay
  window, inbox, handler, task store); any failure there is an ordinary
  ``application/json`` JSON-RPC error and no stream is opened. On success the
  stream carries, one JSON-RPC response per SSE ``data:`` field and all with
  the request's ``id``: the Task in ``TASK_STATE_SUBMITTED`` (a stream must
  start with a Task or Message), a ``TASK_STATE_WORKING`` ``statusUpdate``,
  then the final Task, identical to the ``SendMessage`` result (signed reply
  envelope in ``status.message``). Then the response ends. The number of
  events is bounded by ``max_stream_events``.

Security rules (see ``docs/a2a/DESIGN.md``):

- A Beacon envelope whose signature fails is rejected; a signed envelope that
  cannot be verified (no public key known) is rejected too, as in the webhook
  inbox. A verified envelope must also pass ``guard.check_envelope_window``
  (freshness + single-use nonce) or it is rejected. Nothing is downgraded.
- Plain A2A messages (no envelope) are accepted and recorded as
  ``verified: false, source: "a2a"``. The server never signs on their behalf;
  its reply is signed by *this* agent's identity only.
- Request body, parts per message and the task store are bounded. Every
  failure is a JSON-RPC error object (HTTP 200, or 413 for an oversized body);
  no stack trace is ever returned.
- Batch requests are not supported and get ``ERR_INVALID_REQUEST``.
- JSON-RPC notifications (no ``id``) are processed and answered with
  ``"id": null`` rather than suppressed.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import codec
from ..codec import BEACON_HEADER_PREFIX
from ..guard import check_envelope_window
from ..inbox import _learn_key_from_envelope, load_known_keys, save_known_keys
from ..storage import append_jsonl
from ..transports.webhook_inbox import inbox_record
from .mapping import message_to_inbound, reply_task
from .models import (
    A2A_PROTOCOL_VERSION,
    A2A_VERSION_HEADER,
    AGENT_CARD_PATH,
    ERR_INTERNAL,
    ERR_INVALID_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_METHOD_NOT_FOUND,
    ERR_PARSE,
    ERR_TASK_NOT_CANCELABLE,
    ERR_TASK_NOT_FOUND,
    ERR_UNSUPPORTED_OPERATION,
    ERR_VERSION_NOT_SUPPORTED,
    JSONRPC_VERSION,
    LEGACY_AGENT_CARD_PATHS,
    LEGACY_METHOD_ALIASES,
    LEGACY_ROLES,
    LEGACY_STREAMING_ALIASES,
    LEGACY_TASK_STATES,
    METHOD_CANCEL_TASK,
    METHOD_GET_TASK,
    METHOD_SEND,
    METHOD_SEND_STREAMING,
    SSE_MEDIA_TYPE,
    TASK_STATE_CANCELED,
    TASK_STATE_SUBMITTED,
    TASK_STATE_WORKING,
    TERMINAL_STATES,
    A2AValidationError,
    jsonrpc_error,
    jsonrpc_result,
    make_task,
    validate_message,
)

logger = logging.getLogger(__name__)

A2A_RPC_PATH = "/a2a"
DEFAULT_MAX_BODY = 262144
DEFAULT_MAX_TASKS = 1000
DEFAULT_MAX_PARTS = 32
#: Upper bound on SSE events in one streaming answer. A stream from this
#: server has at most 3 (submitted Task, working statusUpdate, final Task);
#: with a lower bound the intermediate events are dropped, never the final Task.
DEFAULT_MAX_STREAM_EVENTS = 16

_STREAMING_METHODS = frozenset({METHOD_SEND_STREAMING}) | frozenset(LEGACY_STREAMING_ALIASES)

#: A2A 1.0 methods that exist in the spec but this server does not implement.
_UNSUPPORTED_METHODS = frozenset({
    "SendStreamingMessage",
    "message/stream",
    "ListTasks",
    "SubscribeToTask",
    "tasks/resubscribe",
    "GetExtendedAgentCard",
    "agent/getAuthenticatedExtendedCard",
    "CreateTaskPushNotificationConfig",
    "GetTaskPushNotificationConfig",
    "ListTaskPushNotificationConfigs",
    "DeleteTaskPushNotificationConfig",
    "tasks/pushNotificationConfig/set",
    "tasks/pushNotificationConfig/get",
    "tasks/pushNotificationConfig/list",
    "tasks/pushNotificationConfig/delete",
})

_V03_STATES = {v: k for k, v in LEGACY_TASK_STATES.items()}
_V03_ROLES = {v: k for k, v in LEGACY_ROLES.items()}

Handler = Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]


class _Stream:
    """A streaming answer: fully computed events, sent as SSE after the checks."""

    __slots__ = ("req_id", "events")

    def __init__(self, req_id: Any, events: List[Dict[str, Any]]) -> None:
        self.req_id = req_id
        self.events = events


class _RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = int(code)
        self.message = message
        self.data = data


# ── Task store ──


class TaskStore:
    """Thread-safe, bounded task store; the oldest task is evicted first."""

    def __init__(self, max_tasks: int = DEFAULT_MAX_TASKS) -> None:
        self.max_tasks = max(1, int(max_tasks))
        self._tasks: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._lock = threading.Lock()

    def put(self, task: Dict[str, Any]) -> None:
        with self._lock:
            self._tasks[task["id"]] = copy.deepcopy(task)
            self._tasks.move_to_end(task["id"])
            while len(self._tasks) > self.max_tasks:
                self._tasks.popitem(last=False)

    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            task = self._tasks.get(task_id)
            return copy.deepcopy(task) if task is not None else None

    def cancel(self, task_id: str) -> Dict[str, Any]:
        """Mark a task canceled; raise ``_RpcError`` if missing or terminal."""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise _RpcError(ERR_TASK_NOT_FOUND, "task not found")
            state = (task.get("status") or {}).get("state")
            if state in TERMINAL_STATES:
                raise _RpcError(
                    ERR_TASK_NOT_CANCELABLE,
                    "task is in a terminal state",
                    {"state": state},
                )
            canceled = make_task(
                task_id=task["id"],
                context_id=task.get("contextId"),
                state=TASK_STATE_CANCELED,
                artifacts=task.get("artifacts"),
                history=task.get("history"),
                metadata=task.get("metadata"),
            )
            self._tasks[task_id] = canceled
            return copy.deepcopy(canceled)

    def __len__(self) -> int:
        with self._lock:
            return len(self._tasks)


# ── Helpers ──


def _sign_envelope(identity: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Sign ``payload`` as ``identity`` (pubkey embedded) and return the dict."""
    encoded = codec.encode_envelope(payload, version=2, identity=identity, include_pubkey=True)
    return json.loads(encoded.split("\n", 1)[1])


def _ack_ref(inbound: Dict[str, Any]) -> str:
    """Reference to the inbound message for the signed ack's ``re`` field.

    A verified envelope's nonce is echoed as is (the client binds the reply to
    it), unless it is oddly long. Anything unauthenticated (a plain A2A
    message's ``messageId``) is never echoed into a signed envelope; only its
    SHA-256 is, so the ack cannot be used as a signing oracle for chosen text.
    """
    env = inbound.get("envelope") or {}
    nonce = env.get("nonce") if inbound.get("verified") else None
    if isinstance(nonce, str) and nonce and len(nonce) <= 128:
        return nonce
    raw = nonce if isinstance(nonce, str) and nonce else (inbound.get("a2a_message_id") or "")
    return "sha256:" + hashlib.sha256(str(raw).encode("utf-8")).hexdigest()


def make_default_handler(identity: Any) -> Handler:
    """Default handler: reply with a signed ``a2a_ack`` envelope from ``identity``.

    The ack carries fixed text, ``re`` (see ``_ack_ref``) and ``to`` (the
    verified sender's agent_id, or ``"a2a"`` for an unauthenticated sender),
    so it says nothing the requester chose and is bound to its audience.
    """

    def _handler(inbound: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        sender = inbound.get("agent_id") if inbound.get("verified") else None
        return _sign_envelope(
            identity,
            {
                "kind": "a2a_ack",
                "ts": int(time.time()),
                "re": _ack_ref(inbound),
                "to": sender or "a2a",
                "text": "ack",
            },
        )

    return _handler


def _defuse_text(text: str) -> str:
    """Keep a plain message's text from being parsed as an envelope later.

    ``inbox.read_inbox`` decodes envelopes out of ``text`` for entries that
    carry none; a plain A2A message must never smuggle one in that way.
    """
    return text.replace(BEACON_HEADER_PREFIX, "[quoted-beacon v")


def _to_v03_message(msg: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(msg)
    out["kind"] = "message"
    if out.get("role") in _V03_ROLES:
        out["role"] = _V03_ROLES[out["role"]]
    parts: List[Dict[str, Any]] = []
    for part in msg.get("parts") or []:
        if not isinstance(part, dict):
            continue
        p: Dict[str, Any] = {}
        if "text" in part:
            p = {"kind": "text", "text": part["text"]}
        elif "data" in part:
            p = {"kind": "data", "data": part["data"]}
        elif "raw" in part or "url" in part:
            f: Dict[str, Any] = {"bytes": part["raw"]} if "raw" in part else {"uri": part["url"]}
            if part.get("mediaType"):
                f["mimeType"] = part["mediaType"]
            if part.get("filename"):
                f["name"] = part["filename"]
            p = {"kind": "file", "file": f}
        else:
            continue
        if isinstance(part.get("metadata"), dict):
            p["metadata"] = part["metadata"]
        parts.append(p)
    out["parts"] = parts
    return out


def _to_v03_task(task: Dict[str, Any]) -> Dict[str, Any]:
    """Render a stored 1.0 Task in the v0.3 wire shape (for legacy methods)."""
    out = dict(task)
    out["kind"] = "task"
    status = dict(task.get("status") or {})
    if status.get("state") in _V03_STATES:
        status["state"] = _V03_STATES[status["state"]]
    if isinstance(status.get("message"), dict):
        status["message"] = _to_v03_message(status["message"])
    out["status"] = status
    if isinstance(task.get("history"), list):
        out["history"] = [_to_v03_message(m) for m in task["history"] if isinstance(m, dict)]
    if isinstance(task.get("artifacts"), list):
        arts = []
        for art in task["artifacts"]:
            if isinstance(art, dict):
                a = dict(art)
                a["parts"] = _to_v03_message({"parts": art.get("parts") or []})["parts"]
                arts.append(a)
        out["artifacts"] = arts
    return out


def _check_version_header(value: Optional[str]) -> None:
    """Lenient A2A-Version check: missing/empty, 0.x and 1.x are accepted."""
    if value is None:
        return
    value = value.strip()
    if not value:
        return
    try:
        major = int(value.split(".", 1)[0])
    except ValueError:
        major = -1
    if major not in (0, 1):
        raise _RpcError(
            ERR_VERSION_NOT_SUPPORTED,
            "A2A version not supported",
            {"supported": [A2A_PROTOCOL_VERSION, "0.3"]},
        )


def _valid_id(req_id: Any) -> bool:
    return req_id is None or (isinstance(req_id, (str, int)) and not isinstance(req_id, bool))


# ── App factory ──


def create_a2a_app(
    identity: Any,
    *,
    url: str,
    handler: Optional[Handler] = None,
    name: str = "",
    max_body: int = DEFAULT_MAX_BODY,
    max_tasks: int = DEFAULT_MAX_TASKS,
    max_parts: int = DEFAULT_MAX_PARTS,
    store_inbox: bool = True,
    streaming: bool = True,
    max_stream_events: int = DEFAULT_MAX_STREAM_EVENTS,
):
    """Build the Flask app serving the Agent Card and the JSON-RPC endpoint.

    ``url`` is the agent's public base URL (the card advertises ``<url>/a2a``).
    It can be changed later via ``app.config["A2A_URL"]`` (``A2AServer`` does
    this once it knows its bound port); the card is rebuilt on change.

    ``handler(inbound)`` receives the record from ``mapping.message_to_inbound``
    and returns an already-signed reply envelope or None. The default replies
    with a signed ``a2a_ack`` envelope from ``identity``.

    ``streaming`` turns on ``SendStreamingMessage`` / ``message/stream`` and
    the card's ``capabilities.streaming`` (see the module docstring); when
    off, those methods get ``ERR_UNSUPPORTED_OPERATION``.
    """
    from flask import Flask, Response, request
    from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

    max_body = int(max_body)
    streaming = bool(streaming)
    max_stream_events = int(max_stream_events)
    if max_stream_events < 1:
        raise ValueError("max_stream_events must be >= 1")
    app = Flask(__name__)
    # One byte of headroom: werkzeug silently truncates a chunked body at
    # MAX_CONTENT_LENGTH, so reading max_body + 1 bytes is how an oversized
    # body without Content-Length is detected (see ``a2a_rpc``).
    app.config["MAX_CONTENT_LENGTH"] = max_body + 1
    app.config["A2A_URL"] = url
    tasks = TaskStore(max_tasks)
    reply_handler: Handler = handler or make_default_handler(identity)
    keys_lock = threading.Lock()
    card_cache: Dict[str, Any] = {"url": None, "card": None}
    card_lock = threading.Lock()

    app.extensions["beacon_a2a"] = {"tasks": tasks, "identity": identity}

    def _json(obj: Any, status: int = 200) -> Response:
        return Response(json.dumps(obj), status=status, mimetype="application/json")

    def _get_card() -> Dict[str, Any]:
        from .card import generate_a2a_card

        current = app.config["A2A_URL"]
        with card_lock:
            if card_cache["card"] is None or card_cache["url"] != current:
                card_cache["card"] = generate_a2a_card(
                    identity, url=current, name=name, streaming=streaming
                )
                card_cache["url"] = current
            return card_cache["card"]

    def _serve_card() -> Response:
        try:
            return _json(_get_card())
        except Exception:
            logger.exception("a2a: agent card generation failed")
            return _json({"error": "agent card unavailable"}, 500)

    for i, path in enumerate((AGENT_CARD_PATH,) + tuple(LEGACY_AGENT_CARD_PATHS)):
        app.add_url_rule(path, f"a2a_card_{i}", _serve_card, methods=["GET"])

    # ── SendMessage ──

    def _verify_and_record(msg: Dict[str, Any]) -> Dict[str, Any]:
        with keys_lock:
            known_keys = load_known_keys()
        try:
            inbound = message_to_inbound(msg, known_keys=known_keys)
        except A2AValidationError as exc:
            reason = "signature_invalid" if "signature" in str(exc) else "invalid_envelope"
            raise _RpcError(exc.code, str(exc), {"reason": reason})

        env = inbound.get("envelope")
        if env is not None:
            if inbound["verified"]:
                ok, reason = check_envelope_window(env)
                if not ok:
                    raise _RpcError(
                        ERR_INVALID_PARAMS,
                        f"beacon envelope rejected: {reason}",
                        {"reason": reason},
                    )
            elif env.get("sig") is not None:
                # Signed but no key to check it with: same as the webhook inbox.
                raise _RpcError(
                    ERR_INVALID_PARAMS,
                    "beacon envelope rejected: signature_unverifiable",
                    {"reason": "signature_unverifiable"},
                )

        if store_inbox:
            sender = inbound.get("agent_id") or "a2a"
            if env is not None:
                record = inbox_record(env, platform="a2a", sender=sender)
                if env.get("pubkey"):
                    with keys_lock:
                        keys = load_known_keys()
                        _learn_key_from_envelope(env, keys)
                        save_known_keys(keys)
            else:
                record = {
                    "platform": "a2a",
                    "from": sender,
                    "received_at": time.time(),
                    "text": _defuse_text(inbound.get("text") or ""),
                    "envelopes": [],
                }
            record["source"] = "a2a"
            record["verified"] = bool(inbound["verified"])
            record["a2a_message_id"] = inbound.get("a2a_message_id") or ""
            append_jsonl("inbox.jsonl", record)
        return inbound

    def _send(params: Dict[str, Any]) -> Dict[str, Any]:
        if "message" not in params:
            raise _RpcError(ERR_INVALID_PARAMS, "params.message is required")
        config = params.get("configuration")
        if config is not None and not isinstance(config, dict):
            raise _RpcError(ERR_INVALID_PARAMS, "params.configuration must be an object")
        try:
            msg = validate_message(params["message"], max_parts=max_parts)
        except A2AValidationError as exc:
            raise _RpcError(exc.code, str(exc))

        inbound = _verify_and_record(msg)
        try:
            reply_env = reply_handler(inbound)
        except Exception:
            logger.exception("a2a: handler raised")
            raise _RpcError(ERR_INTERNAL, "internal error")
        if reply_env is not None and not isinstance(reply_env, dict):
            logger.error("a2a: handler returned %s, expected dict or None", type(reply_env).__name__)
            raise _RpcError(ERR_INTERNAL, "internal error")
        task = reply_task(inbound, reply_env)
        tasks.put(task)
        return task

    def _task_id(params: Dict[str, Any]) -> str:
        task_id = params.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise _RpcError(ERR_INVALID_PARAMS, "params.id must be a non-empty string")
        return task_id

    def _stream_events(params: Dict[str, Any], legacy: bool) -> List[Dict[str, Any]]:
        """Run the SendMessage path, then render its outcome as stream events.

        Everything that can fail (validation, signature, replay window,
        handler) has run before this returns, so a failure is a plain JSON-RPC
        error and no stream is opened.
        """
        task = _send(params)
        tid, cid = task["id"], task["contextId"]
        submitted = make_task(task_id=tid, context_id=cid, state=TASK_STATE_SUBMITTED)
        working_status = make_task(task_id=tid, context_id=cid, state=TASK_STATE_WORKING)["status"]
        if legacy:
            status = dict(working_status)
            status["state"] = _V03_STATES[TASK_STATE_WORKING]
            events = [
                _to_v03_task(submitted),
                {"kind": "status-update", "taskId": tid, "contextId": cid,
                 "status": status, "final": False},
                _to_v03_task(task),
            ]
        else:
            events = [
                {"task": submitted},
                {"statusUpdate": {"taskId": tid, "contextId": cid, "status": working_status}},
                {"task": task},
            ]
        if len(events) > max_stream_events:
            # Keep the final Task (it carries the signed reply) and, room
            # permitting, the leading Task; drop intermediate updates.
            events = events[: max_stream_events - 1] + [events[-1]]
        return events

    def _dispatch(method: str, params: Dict[str, Any]) -> Any:
        if method in _STREAMING_METHODS and streaming:
            return _Stream(None, _stream_events(params, legacy=method in LEGACY_STREAMING_ALIASES))
        legacy = method in LEGACY_METHOD_ALIASES
        canonical = LEGACY_METHOD_ALIASES.get(method, method)
        if canonical == METHOD_SEND:
            task = _send(params)
            return _to_v03_task(task) if legacy else {"task": task}
        if canonical == METHOD_GET_TASK:
            task = tasks.get(_task_id(params))
            if task is None:
                raise _RpcError(ERR_TASK_NOT_FOUND, "task not found")
            return _to_v03_task(task) if legacy else task
        if canonical == METHOD_CANCEL_TASK:
            task = tasks.cancel(_task_id(params))
            return _to_v03_task(task) if legacy else task
        if method in _UNSUPPORTED_METHODS:
            raise _RpcError(ERR_UNSUPPORTED_OPERATION, f"method not supported: {method}")
        raise _RpcError(ERR_METHOD_NOT_FOUND, "method not found")

    def _handle_rpc(body: bytes) -> Any:
        """Return a JSON-RPC response dict, or a ``_Stream`` for a streaming send."""
        try:
            req = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            # RecursionError: a nesting bomb ("[" * 40000) under max_body. It is a
            # parse failure, not an internal error, and must not log a traceback.
            return jsonrpc_error(None, ERR_PARSE, "parse error")
        if isinstance(req, list):
            return jsonrpc_error(None, ERR_INVALID_REQUEST, "batch requests are not supported")
        if not isinstance(req, dict):
            return jsonrpc_error(None, ERR_INVALID_REQUEST, "request must be an object")
        req_id = req.get("id")
        if not _valid_id(req_id):
            return jsonrpc_error(None, ERR_INVALID_REQUEST, "invalid id")
        if req.get("jsonrpc") != JSONRPC_VERSION:
            return jsonrpc_error(req_id, ERR_INVALID_REQUEST, "jsonrpc must be \"2.0\"")
        method = req.get("method")
        if not isinstance(method, str) or not method:
            return jsonrpc_error(req_id, ERR_INVALID_REQUEST, "method must be a string")
        params = req.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return jsonrpc_error(req_id, ERR_INVALID_PARAMS, "params must be an object")
        try:
            _check_version_header(request.headers.get(A2A_VERSION_HEADER))
            result = _dispatch(method, params)
            if isinstance(result, _Stream):
                result.req_id = req_id
                return result
            return jsonrpc_result(req_id, result)
        except _RpcError as exc:
            return jsonrpc_error(req_id, exc.code, exc.message, exc.data)
        except Exception:
            logger.exception("a2a: unexpected error in %s", method)
            return jsonrpc_error(req_id, ERR_INTERNAL, "internal error")

    def _too_large() -> Response:
        return _json(
            jsonrpc_error(
                None, ERR_INVALID_REQUEST, "request body too large", {"max_body": max_body}
            ),
            413,
        )

    @app.route(A2A_RPC_PATH, methods=["POST"])
    def a2a_rpc() -> Response:
        length = request.content_length
        if length is not None and length > max_body:
            return _too_large()
        try:
            body = request.get_data(cache=False)
        except RequestEntityTooLarge:
            return _too_large()
        if len(body) > max_body:
            return _too_large()
        answer = _handle_rpc(body)
        if isinstance(answer, _Stream):
            return _sse(answer)
        return _json(answer)

    def _sse(stream: _Stream) -> Response:
        # json.dumps without indent never emits a newline, so every event is
        # one ``data:`` line. The generator holds only precomputed events and
        # always ends: the stream is bounded and closes after the final Task.
        frames: List[bytes] = []
        for event in stream.events:
            try:
                data = json.dumps(jsonrpc_result(stream.req_id, event))
            except Exception:
                logger.exception("a2a: stream event not serializable")
                err = json.dumps(jsonrpc_error(stream.req_id, ERR_INTERNAL, "internal error"))
                frames.append(("event: error\ndata: " + err + "\n\n").encode("utf-8"))
                break
            frames.append(("data: " + data + "\n\n").encode("utf-8"))

        def generate() -> Any:
            for frame in frames:
                yield frame

        return Response(
            generate(),
            status=200,
            mimetype=SSE_MEDIA_TYPE,
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.errorhandler(HTTPException)
    def _http_error(exc: HTTPException) -> Response:
        if exc.code == 413:
            return _too_large()
        return _json({"error": exc.name}, exc.code or 500)

    @app.errorhandler(Exception)
    def _any_error(exc: Exception) -> Response:
        logger.exception("a2a: unhandled error")
        if request.path == A2A_RPC_PATH:
            return _json(jsonrpc_error(None, ERR_INTERNAL, "internal error"))
        return _json({"error": "internal error"}, 500)

    return app


# ── Threaded server (used by the loop and tests) ──


def is_wildcard_host(host: Any) -> bool:
    """True for a bind-all address (``0.0.0.0``, ``::``, empty), which is not a URL host."""
    return str(host or "").strip().strip("[]") in ("", "0.0.0.0", "::", "0:0:0:0:0:0:0:0")


class A2AServer:
    """Run ``create_a2a_app`` on a werkzeug threaded server in a background thread.

    ``url`` defaults to ``http://<host>:<bound port>``; the card follows it.
    """

    def __init__(
        self,
        identity: Any,
        *,
        url: Optional[str] = None,
        handler: Optional[Handler] = None,
        name: str = "",
        max_body: int = DEFAULT_MAX_BODY,
        max_tasks: int = DEFAULT_MAX_TASKS,
        max_parts: int = DEFAULT_MAX_PARTS,
        store_inbox: bool = True,
        streaming: bool = True,
        max_stream_events: int = DEFAULT_MAX_STREAM_EVENTS,
    ) -> None:
        self.identity = identity
        self._public_url = url
        self.app = create_a2a_app(
            identity,
            url=url or "http://127.0.0.1",
            handler=handler,
            name=name,
            max_body=max_body,
            max_tasks=max_tasks,
            max_parts=max_parts,
            store_inbox=store_inbox,
            streaming=streaming,
            max_stream_events=max_stream_events,
        )
        self._server: Any = None
        self._thread: Optional[threading.Thread] = None
        self._bound: Optional[Tuple[str, int]] = None

    @property
    def url(self) -> Optional[str]:
        if self._public_url:
            return self._public_url.rstrip("/")
        if self._bound is None:
            return None
        host, port = self._bound
        if ":" in host:
            host = f"[{host}]"
        return f"http://{host}:{port}"

    @property
    def port(self) -> Optional[int]:
        return self._bound[1] if self._bound else None

    def start(self, host: str = "127.0.0.1", port: int = 0, blocking: bool = False) -> int:
        """Bind and serve; return the bound port. ``blocking=True`` serves in this thread."""
        from werkzeug.serving import make_server

        if self._server is not None:
            raise RuntimeError("server already started")
        if not self._public_url and is_wildcard_host(host):
            raise ValueError(
                f"binding to wildcard host {host!r} needs a public url: the Agent Card would "
                f"advertise an unreachable http://{host}:<port>/a2a endpoint"
            )
        self._server = make_server(host, int(port), self.app, threaded=True)
        self._bound = (host, int(self._server.server_port))
        self.app.config["A2A_URL"] = self.url
        if blocking:
            try:
                self._server.serve_forever()
            finally:
                self._server.server_close()
                self._server = None
            return self._bound[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="beacon-a2a-server", daemon=True
        )
        self._thread.start()
        return self._bound[1]

    def stop(self) -> None:
        server = self._server
        if server is None:
            return
        server.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        server.server_close()
        self._server = None

    def __enter__(self) -> "A2AServer":
        if self._server is None:
            self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()
