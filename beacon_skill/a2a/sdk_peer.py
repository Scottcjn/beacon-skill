"""An official ``a2a-sdk`` A2A *server*, in-process, for interop tests.

The interop loop already drives our Flask server with the official SDK
*client*. This module closes the other direction: it serves an agent built
on the official SDK server stack (``DefaultRequestHandler`` +
``InMemoryTaskStore`` + ``create_jsonrpc_routes`` / ``create_agent_card_routes``
on Starlette, run by uvicorn on ``127.0.0.1:<ephemeral>`` in a background
thread) so that the Beacon :class:`~beacon_skill.a2a.client.A2AClient` can be
pointed at it.

Two agents:

* ``mode="plain"``: an echo agent with no Beacon awareness. It answers every
  message with a completed Task whose status message (role agent) echoes the
  caller's parts back verbatim after a ``"echo:"`` text part, which is what
  many real A2A agents do. If the caller signed a Beacon envelope, that echo
  therefore carries the caller's *own* signed envelope back; the Beacon client
  must not count it as a verified reply. A message whose text is exactly
  :data:`HOLD_TEXT` leaves the task in ``TASK_STATE_INPUT_REQUIRED`` (not
  terminal), so ``CancelTask`` can be exercised. The card lists an HTTP+JSON
  interface (served for real under ``/rest``) before the JSON-RPC one, so a
  client has to pick the JSON-RPC interface rather than the first one.
* ``mode="beacon"``: a Beacon-aware agent with its own ``AgentIdentity``. It
  pulls the ``beacon_envelope`` out of the incoming data part, verifies it with
  ``mapping.message_to_inbound`` (which undoes the protobuf int->float change)
  and ``guard.check_envelope_window`` (freshness + single-use nonce), and
  answers with an envelope signed by its own identity, bound the way the
  Beacon client expects (``re`` = the inbound nonce, role agent, in the Task's
  status message). An envelope that fails verification gets a
  ``TASK_STATE_REJECTED`` task with the reason; it is never downgraded or
  answered with a signature. Its card is the Beacon A2A card
  (``card.generate_a2a_card``) parsed into the SDK's ``AgentCard`` proto.
  A message whose text (the envelope's ``text`` when an envelope is present)
  is exactly :data:`HOLD_TEXT` leaves the task in
  ``TASK_STATE_INPUT_REQUIRED`` with an unsigned agent message, so
  ``GetTask`` / ``CancelTask`` can be exercised against this agent too.

``v03=True`` turns on the SDK's v0.3 compatibility on the JSON-RPC route
(``enable_v0_3_compat``) and advertises that interface as
``protocolVersion: "0.3"``, so a client has to speak v0.3 to it (method names
``message/send`` etc., ``kind`` discriminators, ``A2A-Version: 0.3``).

Every import of ``a2a`` / ``starlette`` / ``uvicorn`` / ``google.protobuf`` is
done lazily inside functions, so this module imports fine without the
optional ``a2a`` extra. :func:`sdk_server_available` says whether it can run.
"""

from __future__ import annotations

import collections
import json
import logging
import socket
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple

from .. import codec
from .models import (
    A2A_PROTOCOL_VERSION,
    LEGACY_PROTOCOL_VERSION,
    PROTOCOL_BINDING_JSONRPC,
    ROLE_AGENT,
    A2AValidationError,
)

#: Text that makes either agent stop in TASK_STATE_INPUT_REQUIRED.
HOLD_TEXT = "beacon-sdk-peer:hold"

MODE_PLAIN = "plain"
MODE_BEACON = "beacon"
_MODES = (MODE_PLAIN, MODE_BEACON)

_JSONRPC_PATH = "/a2a"  # the path card.rpc_url_for() advertises
_REST_PREFIX = "/rest"
_START_TIMEOUT = 10.0
_MAX_LOG = 64

logger = logging.getLogger(__name__)


def sdk_server_available() -> Tuple[bool, str]:
    """Return ``(True, "")`` if the SDK server stack can run, else ``(False, reason)``."""
    try:
        import a2a.server.agent_execution  # noqa: F401
        import a2a.server.request_handlers  # noqa: F401
        import a2a.server.routes  # noqa: F401
        import a2a.server.tasks  # noqa: F401
        import a2a.types  # noqa: F401
        import starlette.applications  # noqa: F401
        import uvicorn  # noqa: F401
        from google.protobuf import json_format  # noqa: F401
    except Exception as exc:  # ImportError, or a broken install
        return False, (
            "a2a-sdk server stack not installed (pip install 'beacon-skill[a2a]'): %s" % (exc,)
        )
    return True, ""


def _sign(identity: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
    wire = codec.encode_envelope(payload, version=2, identity=identity, include_pubkey=True)
    return json.loads(wire.split("\n", 1)[1])


def _plain_card_dict(base_url: str, name: str) -> Dict[str, Any]:
    return {
        "name": name,
        "description": "Plain echo agent served by the official a2a-sdk (no Beacon awareness).",
        "version": "1.0.0",
        "supportedInterfaces": [
            # Listed first on purpose: a client must choose JSON-RPC, not the first entry.
            {"url": base_url + _REST_PREFIX, "protocolBinding": "HTTP+JSON",
             "protocolVersion": A2A_PROTOCOL_VERSION},
            {"url": base_url + _JSONRPC_PATH, "protocolBinding": PROTOCOL_BINDING_JSONRPC,
             "protocolVersion": A2A_PROTOCOL_VERSION},
        ],
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "skills": [{"id": "echo", "name": "Echo", "description": "Echoes the input parts.",
                    "tags": ["echo"]}],
    }


def _make_executor(mode: str, identity: Any, inbound_log: Deque[Dict[str, Any]]) -> Any:
    """Build the AgentExecutor for ``mode`` (SDK imports happen here)."""
    from a2a.helpers.proto_helpers import new_task_from_user_message, new_text_part
    from a2a.server.agent_execution import AgentExecutor
    from a2a.server.tasks import TaskUpdater
    from a2a.types import Message, Part
    from google.protobuf import json_format

    from ..guard import check_envelope_window
    from .mapping import envelope_to_message, message_to_inbound

    async def _start(context: Any, event_queue: Any, metadata: Optional[Dict[str, Any]] = None) -> Any:
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            if metadata:
                task.metadata.update(metadata)
            await event_queue.enqueue_event(task)
        return TaskUpdater(event_queue, task.id, task.context_id)

    class PlainEchoExecutor(AgentExecutor):
        async def execute(self, context: Any, event_queue: Any) -> None:
            updater = await _start(context, event_queue)
            text = context.get_user_input()
            if text == HOLD_TEXT:
                await updater.requires_input(updater.new_agent_message([new_text_part("waiting for input")]))
                return
            parts: List[Any] = [new_text_part("echo: " + text)]
            for part in context.message.parts:
                copy = Part()
                copy.CopyFrom(part)
                parts.append(copy)
            await updater.complete(updater.new_agent_message(parts))

        async def cancel(self, context: Any, event_queue: Any) -> None:
            updater = TaskUpdater(event_queue, context.task_id, context.context_id)
            await updater.cancel()

    class BeaconAwareExecutor(AgentExecutor):
        async def execute(self, context: Any, event_queue: Any) -> None:
            msg = json_format.MessageToDict(context.message)
            reason: Optional[str] = None
            inbound: Optional[Dict[str, Any]] = None
            try:
                inbound = message_to_inbound(msg)
            except A2AValidationError as exc:
                reason = "signature_invalid" if "signature" in str(exc) else "invalid_envelope"
            env = inbound.get("envelope") if inbound else None
            if inbound is not None and env is not None:
                if inbound["verified"]:
                    ok, why = check_envelope_window(env)
                    if not ok:
                        reason = why
                elif env.get("sig") is not None:
                    reason = "signature_unverifiable"
            inbound_log.append({
                "verified": bool(inbound and inbound["verified"] and reason is None),
                "agent_id": inbound.get("agent_id") if inbound else None,
                "nonce": env.get("nonce") if isinstance(env, dict) else None,
                "rejected": reason,
            })

            if reason is not None:
                updater = await _start(context, event_queue, {
                    "beacon": {"inbound_verified": False, "rejected": reason}})
                await updater.reject(updater.new_agent_message(
                    [new_text_part("beacon envelope rejected: %s" % reason)]))
                return

            verified = bool(inbound is not None and inbound["verified"])
            nonce = env.get("nonce") if verified and isinstance(env, dict) else None
            updater = await _start(context, event_queue, {
                "beacon": {
                    "inbound_verified": verified,
                    "inbound_agent_id": inbound.get("agent_id") if verified and inbound else None,
                    "re": nonce,
                }})
            if inbound is not None and inbound.get("text") == HOLD_TEXT:
                # Park the task (not terminal) so GetTask / CancelTask can be
                # exercised against this agent. Nothing is signed here.
                await updater.requires_input(updater.new_agent_message(
                    [new_text_part("waiting for input")]))
                return
            if not verified or not isinstance(nonce, str) or not nonce:
                # Never sign anything for an unauthenticated sender.
                await updater.complete(updater.new_agent_message(
                    [new_text_part("ack (unverified sender; no signed reply)")]))
                return
            reply = _sign(identity, {
                "kind": "a2a_ack",
                "ts": int(time.time()),
                "re": nonce,
                "to": (inbound or {}).get("agent_id") or "a2a",
                "text": "ack from an a2a-sdk server",
            })
            reply_msg = envelope_to_message(
                reply, role=ROLE_AGENT, context_id=updater.context_id, task_id=updater.task_id)
            proto = json_format.ParseDict(reply_msg, Message())
            await updater.complete(proto)

        async def cancel(self, context: Any, event_queue: Any) -> None:
            updater = TaskUpdater(event_queue, context.task_id, context.context_id)
            await updater.cancel()

    if mode == MODE_BEACON:
        return BeaconAwareExecutor()
    return PlainEchoExecutor()


class SDKPeer:
    """Run an official a2a-sdk A2A server on ``127.0.0.1:<ephemeral>``.

    ``mode`` is ``"plain"`` or ``"beacon"`` (see the module docstring). In
    beacon mode ``identity`` is the agent's own ``AgentIdentity`` (a fresh one
    is generated, never saved, when omitted). ``inbound_log`` holds what the
    beacon agent saw (verified?, agent_id, nonce, rejected reason), newest last.
    """

    def __init__(
        self, mode: str = MODE_PLAIN, *, identity: Any = None, name: str = "", v03: bool = False
    ) -> None:
        if mode not in _MODES:
            raise ValueError("mode must be one of %r" % (_MODES,))
        if mode == MODE_BEACON and identity is None:
            from ..identity import AgentIdentity

            identity = AgentIdentity.generate()
        self.mode = mode
        self.identity = identity
        self.name = name or ("sdk-%s-peer" % mode)
        self.v03 = bool(v03)
        self.inbound_log: Deque[Dict[str, Any]] = collections.deque(maxlen=_MAX_LOG)
        self._server: Any = None
        self._thread: Optional[threading.Thread] = None
        self._url: Optional[str] = None

    @property
    def url(self) -> Optional[str]:
        """Base URL (``http://127.0.0.1:<port>``) once started."""
        return self._url

    @property
    def rpc_url(self) -> Optional[str]:
        return self._url + _JSONRPC_PATH if self._url else None

    def _card(self, base_url: str) -> Any:
        from a2a.types import AgentCard
        from google.protobuf import json_format

        if self.mode == MODE_BEACON:
            from .card import generate_a2a_card

            card = generate_a2a_card(self.identity, url=base_url, name=self.name)
        else:
            card = _plain_card_dict(base_url, self.name)
        if self.v03:
            for iface in card.get("supportedInterfaces") or []:
                if iface.get("protocolBinding") == PROTOCOL_BINDING_JSONRPC:
                    iface["protocolVersion"] = LEGACY_PROTOCOL_VERSION
        # 1.0 proto has no top-level url/preferredTransport/protocolVersion.
        return json_format.ParseDict(card, AgentCard(), ignore_unknown_fields=True)

    def start(self) -> str:
        """Start serving; return the base URL. Raises RuntimeError if the SDK is missing."""
        if self._thread is not None:
            raise RuntimeError("SDKPeer already started")
        ok, reason = sdk_server_available()
        if not ok:
            raise RuntimeError(reason)
        import uvicorn
        from a2a.server.request_handlers import DefaultRequestHandler
        from a2a.server.routes import (
            create_agent_card_routes,
            create_jsonrpc_routes,
            create_rest_routes,
        )
        from a2a.server.tasks import InMemoryTaskStore
        from starlette.applications import Starlette

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            base_url = "http://127.0.0.1:%d" % sock.getsockname()[1]
            card = self._card(base_url)
            handler = DefaultRequestHandler(
                agent_executor=_make_executor(self.mode, self.identity, self.inbound_log),
                task_store=InMemoryTaskStore(),
                agent_card=card,
            )
            routes = list(create_agent_card_routes(card))
            routes += create_jsonrpc_routes(handler, _JSONRPC_PATH, enable_v0_3_compat=self.v03)
            if self.mode == MODE_PLAIN:
                routes += create_rest_routes(handler, path_prefix=_REST_PREFIX)
            app = Starlette(routes=routes)
            server = uvicorn.Server(uvicorn.Config(
                app, log_level="warning", access_log=False, lifespan="off"))
        except Exception:
            sock.close()
            raise

        def _run() -> None:
            try:
                server.run(sockets=[sock])
            except Exception:  # pragma: no cover - reported via `started`
                logger.exception("sdk_peer: server crashed")
            finally:
                sock.close()

        thread = threading.Thread(target=_run, name="beacon-sdk-peer", daemon=True)
        thread.start()
        deadline = time.monotonic() + _START_TIMEOUT
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                server.should_exit = True
                thread.join(2.0)
                raise RuntimeError("a2a-sdk server did not start")
            time.sleep(0.01)
        self._server, self._thread, self._url = server, thread, base_url
        return base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(5.0)
        self._server = self._thread = None

    def __enter__(self) -> "SDKPeer":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()


__all__ = [
    "HOLD_TEXT",
    "MODE_BEACON",
    "MODE_PLAIN",
    "SDKPeer",
    "sdk_server_available",
]
