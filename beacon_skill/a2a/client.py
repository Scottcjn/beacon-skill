"""A2A HTTP client (JSON-RPC binding) for Beacon.

Talks to any A2A agent: fetches its Agent Card, finds the JSON-RPC endpoint,
and calls ``SendMessage`` / ``GetTask`` / ``CancelTask``. ``send_envelope``
carries a signed Beacon envelope inside an A2A Message and verifies the
reply envelope (if any) with ``codec.verify_envelope`` (via ``mapping``).

Safety rules (DESIGN.md "Hard rules"):

- Every request has a timeout; the body read also has an overall deadline,
  so a slow-drip server cannot hold the client forever.
- TLS verification is on by default (``verify_ssl=True``).
- Response bodies are read in chunks and capped at ``max_response_bytes``
  (default 1 MiB); a larger body raises ``A2AError``.
- Redirects are never followed automatically. A redirect is followed by hand
  only when it stays on the same origin (scheme, host, port), at most
  ``_MAX_REDIRECTS`` times, and only when the method is kept (GET, or a
  307/308 for POST).
- The card's RPC ``url`` is used only when it has the same origin as the card
  itself, unless ``allow_cross_origin=True`` (SSRF guard).
- JSON-RPC responses must echo the request ``id``; error objects become
  ``A2AError`` with the server's ``code`` / ``message`` / ``data``.
- The header phase is bounded too: on a session the client creates itself,
  a transport adapter arms a watchdog on the connection's socket when the
  request is sent and disarms it once the status line and headers are in.
  At the deadline the socket is shut down, so a server that drips its
  headers one byte at a time cannot outlast ``timeout``. A caller-supplied
  ``session`` is left untouched; there, and through SOCKS proxies, the header
  phase is bounded only by the per-recv socket timeout.
- Streaming (``stream_message`` / ``stream_envelope``): one overall deadline
  covers headers and the whole stream, total bytes are capped at
  ``max_response_bytes``, each SSE event at ``max_event_bytes`` and the
  number of events at ``max_stream_events``.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter

from ..guard import DEFAULT_MAX_AGE_S, DEFAULT_MAX_FUTURE_SKEW_S
from .mapping import _verify as _verify_envelope_lenient
from .mapping import envelope_to_message, extract_reply_envelope
from .models import (
    A2A_EXTENSIONS_HEADER,
    A2A_PROTOCOL_VERSION,
    A2A_VERSION_HEADER,
    AGENT_CARD_PATH,
    BEACON_EXTENSION_URI,
    ERR_INVALID_AGENT_RESPONSE,
    JSONRPC_VERSION,
    LEGACY_AGENT_CARD_PATHS,
    LEGACY_EXTENSIONS_HEADER,
    LEGACY_METHOD_ALIASES,
    LEGACY_PROTOCOL_VERSION,
    LEGACY_ROLES,
    LEGACY_STREAM_KINDS,
    LEGACY_STREAMING_ALIASES,
    LEGACY_TASK_STATES,
    METHOD_CANCEL_TASK,
    METHOD_GET_TASK,
    METHOD_SEND,
    METHOD_SEND_STREAMING,
    PROTOCOL_BINDING_JSONRPC,
    SSE_MEDIA_TYPE,
    STREAM_RESULT_KEYS,
    A2AValidationError,
    _normalize_part,
    new_id,
)

try:  # pragma: no cover - trivial
    from .. import __version__ as _BEACON_VERSION
except Exception:  # pragma: no cover
    _BEACON_VERSION = "unknown"

#: Client-local error code (never sent on the wire): network failure, policy
#: refusal (cross-origin, redirect, size cap) or a non-JSON reply.
ERR_CLIENT = -32099

DEFAULT_TIMEOUT = 10.0
DEFAULT_MAX_RESPONSE_BYTES = 1024 * 1024
DEFAULT_MAX_EVENT_BYTES = 256 * 1024
DEFAULT_MAX_STREAM_EVENTS = 64
_MAX_REDIRECTS = 3
_CHUNK = 16384
_DEFAULT_PORTS = {"http": 80, "https": 443}
_REDIRECT_CODES = (301, 302, 303, 307, 308)

# v0.3 method names for a peer whose card only offers protocolVersion 0.x.
_LEGACY_METHODS = {current: legacy for legacy, current in LEGACY_METHOD_ALIASES.items()}
_LEGACY_METHODS.update({current: legacy for legacy, current in LEGACY_STREAMING_ALIASES.items()})


class A2AError(Exception):
    """A2A call failed. ``code`` is the JSON-RPC error code (or ``ERR_CLIENT``)."""

    def __init__(self, message: str, code: int = ERR_CLIENT, data: Any = None):
        super().__init__(message)
        self.code = int(code)
        self.data = data

    def __repr__(self) -> str:
        return f"A2AError(code={self.code}, message={str(self)!r})"


# ── URL helpers ──


def _origin(url: str) -> Tuple[str, str, int]:
    """Return ``(scheme, host, port)`` with default ports filled in."""
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError as exc:
        raise A2AError(f"invalid port in URL: {url!r}") from exc
    if port is None:
        port = _DEFAULT_PORTS.get(scheme, 0)
    return scheme, host, port


def _check_http_url(url: str) -> str:
    if not isinstance(url, str) or not url:
        raise A2AError("URL must be a non-empty string")
    parts = urlsplit(url)
    if parts.scheme.lower() not in _DEFAULT_PORTS or not parts.hostname:
        raise A2AError(f"URL must be http(s) with a host: {url!r}")
    _origin(url)  # validates the port
    return url


def _same_origin(a: str, b: str) -> bool:
    return _origin(a) == _origin(b)


def _version_major(value: Any) -> Optional[int]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return int(value.strip().split(".")[0])
    except ValueError:
        return None


def _is_legacy_version(value: Any) -> bool:
    """True for 0.x protocol versions (the SDK's v0.3 compat range)."""
    return _version_major(value) == 0


# ── v0.3 outbound shape ──


def _to_v03_part(part: Dict[str, Any]) -> Dict[str, Any]:
    if "kind" in part:
        return dict(part)
    out: Dict[str, Any] = {}
    if "metadata" in part:
        out["metadata"] = part["metadata"]
    if "text" in part:
        out.update({"kind": "text", "text": part["text"]})
    elif "data" in part:
        out.update({"kind": "data", "data": part["data"]})
    elif "raw" in part or "url" in part:
        file_obj: Dict[str, Any] = {}
        if "raw" in part:
            file_obj["bytes"] = part["raw"]
        else:
            file_obj["uri"] = part["url"]
        if part.get("mediaType"):
            file_obj["mimeType"] = part["mediaType"]
        if part.get("filename"):
            file_obj["name"] = part["filename"]
        out.update({"kind": "file", "file": file_obj})
    else:
        return dict(part)
    return out


def _to_v03_message(message: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(message)
    out["kind"] = "message"
    role = out.get("role")
    if role == "ROLE_USER":
        out["role"] = "user"
    elif role == "ROLE_AGENT":
        out["role"] = "agent"
    parts = out.get("parts")
    if isinstance(parts, list):
        out["parts"] = [_to_v03_part(p) if isinstance(p, dict) else p for p in parts]
    return out


# ── v0.3 inbound shape -> 1.0 ──


def _from_v03_part(part: Any) -> Any:
    if not isinstance(part, dict) or "kind" not in part:
        return part
    try:
        return _normalize_part(part, 0)  # data objects are carried over untouched
    except A2AValidationError:
        return dict(part)  # unknown kind: leave it for the caller to judge


def _from_v03_parts(container: Dict[str, Any]) -> None:
    parts = container.get("parts")
    if isinstance(parts, list):
        container["parts"] = [_from_v03_part(p) for p in parts]


def _from_v03_message(msg: Any) -> Any:
    if not isinstance(msg, dict):
        return msg
    out = dict(msg)
    if out.get("kind") == "message":
        del out["kind"]
    role = out.get("role")
    if isinstance(role, str) and role.lower() in LEGACY_ROLES:
        out["role"] = LEGACY_ROLES[role.lower()]
    _from_v03_parts(out)
    return out


def _from_v03_result(obj: Dict[str, Any]) -> Dict[str, Any]:
    """Render a v0.3 Task or Message in the 1.0 shape.

    Drops the ``kind`` discriminators, maps lowercase roles and task states
    (``"agent"``, ``"completed"``) to ``ROLE_*`` / ``TASK_STATE_*`` and v0.3
    parts to 1.0 parts. A state with no 1.0 equivalent (v0.3 ``"unknown"``)
    is left as received. Data-part payloads are never modified, so a Beacon
    envelope inside still verifies byte for byte.
    """
    if "status" not in obj:
        return _from_v03_message(obj)
    out = dict(obj)
    if out.get("kind") == "task":
        del out["kind"]
    status = out.get("status")
    if isinstance(status, dict):
        status = dict(status)
        state = status.get("state")
        if isinstance(state, str) and state.lower() in LEGACY_TASK_STATES:
            status["state"] = LEGACY_TASK_STATES[state.lower()]
        if "message" in status:
            status["message"] = _from_v03_message(status["message"])
        out["status"] = status
    history = out.get("history")
    if isinstance(history, list):
        out["history"] = [_from_v03_message(m) for m in history]
    artifacts = out.get("artifacts")
    if isinstance(artifacts, list):
        arts: List[Any] = []
        for art in artifacts:
            if isinstance(art, dict):
                art = dict(art)
                art.pop("kind", None)
                _from_v03_parts(art)
            arts.append(art)
        out["artifacts"] = arts
    return out


# ── Header-phase deadline (transport adapter) ──
#
# requests/urllib3 only offer a per-recv read timeout, which a server resets
# by sending one header byte at a time. The socket does not exist until urllib3
# connects inside ``session.request``, so the watchdog is armed from inside the
# connection: when a fresh socket is created (``_new_conn``, which also covers
# the TLS handshake) or a kept-alive one is reused (``request``), and disarmed
# when ``getresponse`` returns (status line + headers parsed). The deadline is
# passed per thread by ``A2AClient._send_once``; with no deadline set the
# connection behaves exactly like urllib3's.

_HEADER_DEADLINE = threading.local()


def _shutdown_sock(sock: Any) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass


class _SockGuard:
    """What the header-phase watchdog shuts down at the deadline.

    For a fresh connection it holds a ``dup()`` of the TCP socket. urllib3
    wraps that socket in TLS afterwards, and ``SSLContext.wrap_socket``
    *detaches* it (its fd becomes -1, the SSLSocket takes the fd over), so a
    watchdog holding the original object would shut down nothing. The dup
    refers to the same connection (``shutdown`` acts on the connection, not
    on one descriptor) and its descriptor is ours, so it can never be closed
    and reused under us. For a reused keep-alive connection the live socket
    (plain or TLS) is used as is; it is not wrapped again.
    """

    def __init__(self, sock: Any, *, dup: bool):
        self._lock = threading.Lock()
        self._owned = False
        self._sock = sock
        if dup:
            try:
                self._sock = sock.dup()
                self._owned = True
            except Exception:  # fall back to the object itself
                self._sock = sock

    def fire(self) -> None:
        with self._lock:
            if self._sock is not None:
                _shutdown_sock(self._sock)

    def release(self) -> None:
        with self._lock:
            sock, self._sock = self._sock, None
            if sock is not None and self._owned:
                try:
                    sock.close()
                except Exception:
                    pass


def _make_deadline_classes() -> Tuple[Any, Any]:
    from urllib3.connection import HTTPConnection, HTTPSConnection
    from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

    class _DeadlineMixin:
        _beacon_timer: Any = None
        _beacon_guard: Any = None

        def _beacon_arm(self, sock: Any, *, dup: bool = False) -> None:
            self._beacon_disarm()
            deadline = getattr(_HEADER_DEADLINE, "value", None)
            if deadline is None or sock is None:
                return
            guard = _SockGuard(sock, dup=dup)
            timer = threading.Timer(max(0.0, deadline - time.monotonic()), guard.fire)
            timer.daemon = True
            self._beacon_guard = guard
            self._beacon_timer = timer
            timer.start()

        def _beacon_disarm(self) -> None:
            timer, guard = self._beacon_timer, self._beacon_guard
            self._beacon_timer = self._beacon_guard = None
            if timer is not None:
                timer.cancel()
            if guard is not None:
                guard.release()

        def _new_conn(self) -> Any:  # fresh TCP socket; TLS wraps (and detaches) it next
            sock = super()._new_conn()  # type: ignore[misc]
            self._beacon_arm(sock, dup=True)
            return sock

        def request(self, *args: Any, **kwargs: Any) -> Any:
            if self._beacon_timer is None:  # reused keep-alive connection
                self._beacon_arm(getattr(self, "sock", None))
            return super().request(*args, **kwargs)  # type: ignore[misc]

        def getresponse(self, *args: Any, **kwargs: Any) -> Any:
            try:
                return super().getresponse(*args, **kwargs)  # type: ignore[misc]
            finally:
                self._beacon_disarm()

        def close(self) -> None:
            self._beacon_disarm()
            super().close()  # type: ignore[misc]

    class _DLHTTPConnection(_DeadlineMixin, HTTPConnection):
        pass

    class _DLHTTPSConnection(_DeadlineMixin, HTTPSConnection):
        pass

    class _DLHTTPPool(HTTPConnectionPool):
        ConnectionCls = _DLHTTPConnection

    class _DLHTTPSPool(HTTPSConnectionPool):
        ConnectionCls = _DLHTTPSConnection

    return _DLHTTPPool, _DLHTTPSPool


class _DeadlineAdapter(HTTPAdapter):
    """``HTTPAdapter`` whose connections honour ``_HEADER_DEADLINE``."""

    _pools: Optional[Dict[str, Any]] = None

    @classmethod
    def _pool_classes(cls) -> Dict[str, Any]:
        if _DeadlineAdapter._pools is None:
            http_pool, https_pool = _make_deadline_classes()
            _DeadlineAdapter._pools = {"http": http_pool, "https": https_pool}
        return dict(_DeadlineAdapter._pools)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = self._pool_classes()

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        from urllib3.poolmanager import ProxyManager

        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        # SOCKS managers use their own connection classes; leave them alone.
        if type(manager) is ProxyManager:
            manager.pool_classes_by_scheme = self._pool_classes()
        return manager


def _deadline_session() -> requests.Session:
    session = requests.Session()
    session.mount("http://", _DeadlineAdapter())
    session.mount("https://", _DeadlineAdapter())
    return session


# ── Client ──


class A2AClient:
    """Minimal, bounded A2A JSON-RPC client.

    ``base_url`` is the agent's base URL; the card is fetched from
    ``base_url + AGENT_CARD_PATH`` (then the legacy paths).
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        verify_ssl: bool = True,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_event_bytes: int = DEFAULT_MAX_EVENT_BYTES,
        max_stream_events: int = DEFAULT_MAX_STREAM_EVENTS,
        allow_cross_origin: bool = False,
        session: Optional[requests.Session] = None,
    ):
        self.base_url = _check_http_url(base_url).rstrip("/")
        try:
            timeout_f = float(timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError("timeout must be a positive number") from exc
        if not timeout_f > 0:  # also rejects NaN
            raise ValueError("timeout must be a positive number")
        if int(max_response_bytes) <= 0:
            raise ValueError("max_response_bytes must be positive")
        self.timeout = timeout_f
        self.verify_ssl = bool(verify_ssl)
        self.max_response_bytes = int(max_response_bytes)
        if int(max_event_bytes) <= 0 or int(max_stream_events) <= 0:
            raise ValueError("max_event_bytes and max_stream_events must be positive")
        self.max_event_bytes = min(int(max_event_bytes), self.max_response_bytes)
        self.max_stream_events = int(max_stream_events)
        self.allow_cross_origin = bool(allow_cross_origin)
        self._own_session = session is None
        self.session = session if session is not None else _deadline_session()
        self._card: Optional[Dict[str, Any]] = None
        self._card_url: Optional[str] = None
        self._rpc_url: Optional[str] = None
        self._legacy = False

    # context manager / cleanup

    def close(self) -> None:
        if self._own_session:
            self.session.close()

    def __enter__(self) -> "A2AClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ── HTTP plumbing ──

    def _headers(self, extensions: Optional[Iterable[str]] = None) -> Dict[str, str]:
        headers = {
            "Accept": "application/json",
            A2A_VERSION_HEADER: A2A_PROTOCOL_VERSION,
            "User-Agent": f"beacon-skill/{_BEACON_VERSION} (a2a-client)",
        }
        ext = [e for e in (extensions or []) if e]
        if ext:
            headers[A2A_EXTENSIONS_HEADER] = ",".join(ext)
        return headers

    def _read_bounded(self, resp: requests.Response, deadline: float) -> bytes:
        declared = resp.headers.get("Content-Length")
        if declared is not None:
            try:
                if int(declared) > self.max_response_bytes:
                    raise A2AError(
                        f"response too large: Content-Length {declared} > {self.max_response_bytes}",
                        data={"reason": "response_too_large"},
                    )
            except ValueError:
                pass
        # The socket timeout is per recv() and resets on every byte, so a
        # server that drips one byte at a time never trips it, and a blocking
        # read of one chunk can outlast the deadline by hours. A watchdog
        # shuts the socket down at the deadline, which makes the blocked read
        # return at once; the error is then reported as a timeout.
        fired = threading.Event()

        def _abort() -> None:
            fired.set()
            _shutdown_response(resp)

        watchdog = threading.Timer(max(0.0, deadline - time.monotonic()), _abort)
        watchdog.daemon = True
        watchdog.start()
        buf = bytearray()
        try:
            for chunk in resp.iter_content(chunk_size=_CHUNK):
                if fired.is_set() or time.monotonic() > deadline:
                    raise A2AError("response read timed out", data={"reason": "timeout"})
                if chunk:
                    buf.extend(chunk)
                    if len(buf) > self.max_response_bytes:
                        raise A2AError(
                            f"response exceeds {self.max_response_bytes} bytes",
                            data={"reason": "response_too_large"},
                        )
        except A2AError:
            raise
        except Exception as exc:
            if fired.is_set():
                raise A2AError("response read timed out", data={"reason": "timeout"}) from exc
            raise
        finally:
            watchdog.cancel()
        if fired.is_set() or time.monotonic() > deadline:
            raise A2AError("response read timed out", data={"reason": "timeout"})
        return bytes(buf)

    def _send_once(
        self,
        method: str,
        url: str,
        *,
        body: Optional[bytes],
        headers: Dict[str, str],
        deadline: float,
        stream_read: bool = False,
    ) -> requests.Response:
        """One ``session.request`` (no redirects, streamed body), header phase bounded.

        ``deadline`` is published to the transport adapter (see
        ``_DeadlineAdapter``) for the duration of the call, so the send and the
        status line + headers must arrive before it.

        The per-recv read timeout is ``self.timeout``, except for an event
        stream (``stream_read``): there it is the time left until ``deadline``,
        so a quiet gap between events (the official SDK server pings only every
        15 s) may last as long as the stream's own deadline allows. The
        deadline watchdogs still bound the whole exchange.
        """
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise A2AError(f"{method} {url} timed out", data={"reason": "timeout"})
        _HEADER_DEADLINE.value = deadline
        try:
            return self.session.request(
                method,
                url,
                data=body,
                headers=headers,
                timeout=(min(self.timeout, remaining), remaining if stream_read else self.timeout),
                verify=self.verify_ssl,
                allow_redirects=False,
                stream=True,
            )
        except requests.RequestException as exc:
            if time.monotonic() >= deadline:
                raise A2AError(
                    f"{method} {url} timed out before the response headers arrived",
                    data={"reason": "timeout"},
                ) from exc
            raise A2AError(f"{method} {url} failed: {exc}", data={"reason": "transport"}) from exc
        finally:
            _HEADER_DEADLINE.value = None

    def _open(
        self,
        method: str,
        url: str,
        *,
        body: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        deadline: Optional[float] = None,
        stream_read: bool = False,
    ) -> Tuple[requests.Response, str, float]:
        """Send a request and follow same-origin redirects by hand.

        Returns ``(response, final_url, deadline)`` with the body still unread;
        the caller must close the response. With ``deadline=None`` every hop
        gets ``self.timeout``; otherwise all hops share ``deadline``.
        """
        origin_url = url
        current = url
        hdrs = dict(headers or {})
        for _hop in range(_MAX_REDIRECTS + 1):
            hop_deadline = deadline if deadline is not None else time.monotonic() + self.timeout
            resp = self._send_once(
                method, current, body=body, headers=hdrs, deadline=hop_deadline,
                stream_read=stream_read,
            )
            if resp.status_code not in _REDIRECT_CODES:
                return resp, current, hop_deadline
            try:
                location = resp.headers.get("Location")
                if not location:
                    raise A2AError(
                        f"redirect {resp.status_code} without Location",
                        data={"reason": "redirect"},
                    )
                target = urljoin(current, location)
                if not _same_origin(origin_url, target):
                    raise A2AError(
                        f"refusing cross-origin redirect to {target}",
                        data={"reason": "cross_origin_redirect", "location": target},
                    )
                if method != "GET" and resp.status_code not in (307, 308):
                    raise A2AError(
                        f"refusing {resp.status_code} redirect for {method} (would change method)",
                        data={"reason": "redirect"},
                    )
                current = target
            finally:
                resp.close()
        raise A2AError(f"too many redirects (>{_MAX_REDIRECTS})", data={"reason": "redirect"})

    def _request(
        self,
        method: str,
        url: str,
        *,
        body: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, str, bytes]:
        """Do one HTTP exchange. Returns ``(status, final_url, body_bytes)``.

        Follows same-origin redirects by hand (method-preserving only).
        """
        resp, current, deadline = self._open(method, url, body=body, headers=headers)
        try:
            try:
                content = self._read_bounded(resp, deadline)
            except requests.RequestException as exc:
                raise A2AError(
                    f"reading response from {current} failed: {exc}",
                    data={"reason": "transport"},
                ) from exc
            return resp.status_code, current, content
        finally:
            resp.close()

    @staticmethod
    def _parse_json(content: bytes, what: str) -> Any:
        try:
            return json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            # RecursionError: a nesting bomb ("[" * 40000) fits under every size
            # cap; it is an invalid response, not a crash.
            raise A2AError(
                f"{what} is not valid JSON",
                code=ERR_INVALID_AGENT_RESPONSE,
                data={"reason": "invalid_json"},
            ) from exc

    # ── Agent Card ──

    def get_card(self, *, refresh: bool = False) -> Dict[str, Any]:
        """Fetch the Agent Card (current well-known path, then legacy paths)."""
        if self._card is not None and not refresh:
            return self._card
        errors: List[str] = []
        for path in (AGENT_CARD_PATH,) + tuple(LEGACY_AGENT_CARD_PATHS):
            url = self.base_url + path
            try:
                status, _final, content = self._request("GET", url, headers=self._headers())
            except A2AError as exc:
                # Policy refusals (size, cross-origin redirect) are not "try the
                # next path" situations; surface them.
                reason = (exc.data or {}).get("reason") if isinstance(exc.data, dict) else None
                if reason in ("response_too_large", "cross_origin_redirect"):
                    raise
                errors.append(f"{path}: {exc}")
                continue
            if status != 200:
                errors.append(f"{path}: HTTP {status}")
                continue
            card = self._parse_json(content, f"agent card at {url}")
            if not isinstance(card, dict):
                errors.append(f"{path}: card is not a JSON object")
                continue
            self._card = card
            self._card_url = url
            self._rpc_url = None
            return card
        raise A2AError(
            "could not fetch agent card: " + "; ".join(errors),
            data={"reason": "card_unavailable", "tried": errors},
        )

    def _select_interface(self, card: Dict[str, Any]) -> Tuple[str, bool]:
        """Return ``(raw_url, legacy)`` for the best JSON-RPC interface."""
        candidates: List[Tuple[int, str, bool]] = []
        interfaces = card.get("supportedInterfaces")
        if isinstance(interfaces, list):
            for iface in interfaces:
                if not isinstance(iface, dict):
                    continue
                binding = iface.get("protocolBinding") or iface.get("transport")
                url = iface.get("url")
                if not isinstance(url, str) or not url:
                    continue
                if not isinstance(binding, str) or binding.upper() != PROTOCOL_BINDING_JSONRPC:
                    continue
                version = iface.get("protocolVersion")
                major = _version_major(version)
                if major == 1:
                    candidates.append((0, url, False))
                elif _is_legacy_version(version):
                    candidates.append((1, url, True))
                elif major is None:
                    candidates.append((2, url, False))
        if not candidates:
            # v0.3 card: top-level url + preferredTransport (default JSONRPC).
            url = card.get("url")
            transport = card.get("preferredTransport") or PROTOCOL_BINDING_JSONRPC
            if (
                isinstance(url, str)
                and url
                and isinstance(transport, str)
                and transport.upper() == PROTOCOL_BINDING_JSONRPC
            ):
                version = card.get("protocolVersion") or LEGACY_PROTOCOL_VERSION
                candidates.append((3, url, _is_legacy_version(version)))
        if not candidates:
            raise A2AError(
                "agent card declares no JSON-RPC interface",
                code=ERR_INVALID_AGENT_RESPONSE,
                data={"reason": "no_jsonrpc_interface"},
            )
        candidates.sort(key=lambda c: c[0])
        _rank, url, legacy = candidates[0]
        return url, legacy

    @property
    def card_url(self) -> Optional[str]:
        """URL the Agent Card was fetched from (None before ``get_card``)."""
        return self._card_url

    @property
    def rpc_url(self) -> str:
        """The card's JSON-RPC URL, origin-checked against the card URL."""
        if self._rpc_url is not None:
            return self._rpc_url
        card = self.get_card()
        raw, legacy = self._select_interface(card)
        card_url = self._card_url or self.base_url
        resolved = urljoin(card_url, raw)
        _check_http_url(resolved)
        if not self.allow_cross_origin and not _same_origin(card_url, resolved):
            raise A2AError(
                f"agent card RPC url {resolved} is not same-origin with {card_url} "
                "(pass allow_cross_origin=True to permit)",
                data={"reason": "cross_origin_rpc", "rpc_url": resolved},
            )
        self._rpc_url = resolved
        self._legacy = legacy
        return resolved

    @property
    def legacy(self) -> bool:
        """True when the peer only offers a v0.3 (0.x) JSON-RPC interface."""
        _ = self.rpc_url
        return self._legacy

    # ── JSON-RPC ──

    def _build_rpc(
        self,
        method: str,
        params: Dict[str, Any],
        extensions: Optional[Iterable[str]],
    ) -> Tuple[str, str, Dict[str, str], bytes]:
        """Return ``(rpc_url, request_id, headers, body)`` for a JSON-RPC call."""
        url = self.rpc_url
        wire_method = _LEGACY_METHODS.get(method, method) if self._legacy else method
        req_id = new_id()
        payload = {"jsonrpc": JSONRPC_VERSION, "id": req_id, "method": wire_method, "params": params}
        headers = self._headers(extensions)
        if self._legacy:
            # A v0.3 handler checks A2A-Version against 0.3 (a missing header
            # also means 0.3); announcing 1.0 while calling ``message/send``
            # gets -32009 / "version not supported" from the official SDK.
            headers[A2A_VERSION_HEADER] = LEGACY_PROTOCOL_VERSION
            if A2A_EXTENSIONS_HEADER in headers:
                headers[LEGACY_EXTENSIONS_HEADER] = headers[A2A_EXTENSIONS_HEADER]
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return url, req_id, headers, body

    def _call(
        self,
        method: str,
        params: Dict[str, Any],
        *,
        extensions: Optional[Iterable[str]] = None,
    ) -> Any:
        url, req_id, headers, body = self._build_rpc(method, params, extensions)
        status, _final, content = self._request("POST", url, body=body, headers=headers)
        return self._rpc_result(status, content, req_id, url)

    def _rpc_result(self, status: int, content: bytes, req_id: str, url: str) -> Any:
        """Check one JSON-RPC response body; return ``result`` or raise ``A2AError``."""
        if not content.strip():
            raise A2AError(
                f"empty response (HTTP {status}) from {url}",
                code=ERR_INVALID_AGENT_RESPONSE,
                data={"http_status": status},
            )
        try:
            reply = self._parse_json(content, f"JSON-RPC response (HTTP {status})")
        except A2AError as exc:
            exc.data = {"reason": "invalid_json", "http_status": status}
            raise
        if not isinstance(reply, dict):
            raise A2AError(
                "JSON-RPC response is not an object (batch replies are not supported)",
                code=ERR_INVALID_AGENT_RESPONSE,
                data={"http_status": status},
            )
        error = reply.get("error")
        if error is not None:
            # A parse/invalid-request error may legitimately carry id null.
            if reply.get("id") not in (req_id, None):
                raise A2AError(
                    "JSON-RPC error response id does not match request id",
                    code=ERR_INVALID_AGENT_RESPONSE,
                    data={"expected": req_id, "got": reply.get("id")},
                )
            if not isinstance(error, dict):
                raise A2AError(
                    "JSON-RPC error is not an object",
                    code=ERR_INVALID_AGENT_RESPONSE,
                    data={"error": error},
                )
            code = error.get("code")
            if isinstance(code, bool) or not isinstance(code, int):
                code = ERR_INVALID_AGENT_RESPONSE
            message = error.get("message")
            raise A2AError(
                str(message) if message is not None else f"JSON-RPC error {code}",
                code=code,
                data=error.get("data"),
            )
        if reply.get("id") != req_id:
            raise A2AError(
                "JSON-RPC response id does not match request id",
                code=ERR_INVALID_AGENT_RESPONSE,
                data={"expected": req_id, "got": reply.get("id")},
            )
        if "result" not in reply:
            raise A2AError(
                "JSON-RPC response has neither result nor error",
                code=ERR_INVALID_AGENT_RESPONSE,
                data={"http_status": status},
            )
        if not 200 <= status < 300:
            raise A2AError(
                f"HTTP {status} with a JSON-RPC result",
                code=ERR_INVALID_AGENT_RESPONSE,
                data={"http_status": status},
            )
        return reply["result"]

    @staticmethod
    def _require_object(result: Any, what: str) -> Dict[str, Any]:
        if not isinstance(result, dict):
            raise A2AError(
                f"{what} result is not an object",
                code=ERR_INVALID_AGENT_RESPONSE,
                data={"result_type": type(result).__name__},
            )
        return result

    # ── A2A methods ──

    def send_message(
        self, message: Dict[str, Any], *, extensions: Optional[Iterable[str]] = None
    ) -> Dict[str, Any]:
        """``SendMessage``: return the Task or Message the agent answered with.

        Unwraps the 1.0 ``{"task": ...}`` / ``{"message": ...}`` result; a
        bare Task/Message (v0.3 servers, lenient 1.0 servers) is accepted too.
        A v0.3 peer's answer is returned in the 1.0 shape (see
        ``_from_v03_result``), so callers see one shape whatever the peer speaks.
        """
        if not isinstance(message, dict):
            raise TypeError(f"message must be a dict, got {type(message).__name__}")
        msg = _to_v03_message(message) if self.legacy else message
        params: Dict[str, Any] = {"message": msg}
        if not self._legacy:
            params["configuration"] = {}
        result = self._require_object(self._call(METHOD_SEND, params, extensions=extensions), METHOD_SEND)
        found: Optional[Dict[str, Any]] = None
        for key in ("task", "message"):
            inner = result.get(key)
            if isinstance(inner, dict) and len(result) == 1:
                found = inner
                break
        if found is None and (
            ("status" in result and "id" in result)  # bare Task
            or ("messageId" in result and "parts" in result)  # bare Message
        ):
            found = result
        if found is None:
            raise A2AError(
                "SendMessage result is neither a Task nor a Message",
                code=ERR_INVALID_AGENT_RESPONSE,
                data={"keys": sorted(result)[:20]},
            )
        return _from_v03_result(found) if self._legacy else found

    def get_task(self, task_id: str) -> Dict[str, Any]:
        """``GetTask``: return the Task (1.0 shape, also from a v0.3 peer)."""
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("task_id must be a non-empty string")
        task = self._require_object(self._call(METHOD_GET_TASK, {"id": task_id}), METHOD_GET_TASK)
        return _from_v03_result(task) if self._legacy else task

    def cancel_task(self, task_id: str) -> Dict[str, Any]:
        """``CancelTask``: return the Task (raises A2AError -32002 if not cancelable)."""
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("task_id must be a non-empty string")
        task = self._require_object(
            self._call(METHOD_CANCEL_TASK, {"id": task_id}), METHOD_CANCEL_TASK
        )
        return _from_v03_result(task) if self._legacy else task

    def send_envelope(
        self, envelope: Dict[str, Any], *, known_keys: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Send a (signed) Beacon envelope and verify the reply envelope.

        Returns ``{"result", "reply_envelope", "reply_verified",
        "reply_agent_id", "reply_claimed_agent_id", "reply_signature"}``.

        - ``reply_verified`` is True only if ``codec.verify_envelope`` returned
          True for the reply (after the SDK float normalization in
          ``mapping``; a tampered reply still fails).
        - ``reply_agent_id`` is the reply's ``agent_id`` **only when verified**;
          the unauthenticated claim is in ``reply_claimed_agent_id``.
        - ``reply_signature`` is ``"valid"``, ``"invalid"``, ``"unverifiable"``
          (unsigned or no key), ``"unbound"`` (validly signed but not a reply
          to *this* envelope; see below) or ``"absent"`` (no reply envelope).
        - The reply is taken only from the Task's ``status.message`` (or a
          Message result) with the agent role, never from ``history`` or
          ``artifacts``, where agents commonly echo the request back.
        - A validly signed reply counts as verified only when it is bound to
          this request: its ``re`` equals the sent nonce, its nonce and
          agent_id differ from the sent envelope's, and its ``ts`` is within
          the guard window. Otherwise ``reply_signature="unbound"`` and
          ``reply_unbound_reason`` says why. This stops a peer from passing
          off our own echoed envelope, or an old envelope captured from some
          other agent, as a verified reply.
        """
        message = envelope_to_message(envelope)
        result = self.send_message(message, extensions=[BEACON_EXTENSION_URI])
        return _bind_reply(envelope, result, known_keys)

    # ── Streaming (SendStreamingMessage, SSE) ──

    def stream_message(
        self,
        message: Dict[str, Any],
        *,
        extensions: Optional[Iterable[str]] = None,
        timeout: Optional[float] = None,
    ) -> Iterator[Dict[str, Any]]:
        """``SendStreamingMessage``: yield each StreamResponse as it arrives.

        Every event is returned in the 1.0 shape, a dict with exactly one of
        ``task`` / ``message`` / ``statusUpdate`` / ``artifactUpdate`` (a v0.3
        peer's ``message/stream`` events, bare objects with a ``kind``, are
        converted). A server that answers with plain JSON (an error before the
        stream started, or a single result) is handled too: errors raise
        ``A2AError`` as in ``send_message``.

        Bounds: one overall deadline (``timeout``, default ``self.timeout``)
        for the request, the headers and the whole stream, including the time
        the caller spends between events; ``max_response_bytes`` for the whole
        body; ``max_event_bytes`` per SSE event; ``max_stream_events`` events.
        The request goes out when the returned iterator is first advanced
        (the card is fetched before that); closing it early closes the
        connection.

        As in the official client, an agent whose card does not advertise
        ``capabilities.streaming: true`` gets a plain ``SendMessage`` instead,
        and its result is yielded as a single ``{"task"}`` / ``{"message"}``
        event.
        """
        if not isinstance(message, dict):
            raise TypeError(f"message must be a dict, got {type(message).__name__}")
        total_s = self.timeout if timeout is None else _positive(timeout, "timeout")
        legacy = self.legacy
        caps = self.get_card().get("capabilities")
        if not (isinstance(caps, dict) and caps.get("streaming") is True):
            return self._stream_fallback(message, extensions)
        msg = _to_v03_message(message) if legacy else message
        params: Dict[str, Any] = {"message": msg}
        if not legacy:
            params["configuration"] = {}
        url, req_id, headers, body = self._build_rpc(METHOD_SEND_STREAMING, params, extensions)
        headers["Accept"] = f"{SSE_MEDIA_TYPE}, application/json"
        # Ask for an uncompressed stream: compression buffers events, and the
        # byte caps then measure what actually arrives. A peer that compresses
        # anyway is still decoded (``_raw_chunks``).
        headers["Accept-Encoding"] = "identity"
        return self._stream(url, req_id, headers, body, time.monotonic() + total_s)

    def _stream_fallback(
        self, message: Dict[str, Any], extensions: Optional[Iterable[str]]
    ) -> Iterator[Dict[str, Any]]:
        result = self.send_message(message, extensions=extensions)
        yield {"task": result} if "status" in result else {"message": result}

    def _stream(
        self, url: str, req_id: str, headers: Dict[str, str], body: bytes, deadline: float
    ) -> Iterator[Dict[str, Any]]:
        resp, current, _ = self._open(
            "POST", url, body=body, headers=headers, deadline=deadline, stream_read=True
        )
        try:
            ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != SSE_MEDIA_TYPE:
                try:
                    content = self._read_bounded(resp, deadline)
                except requests.RequestException as exc:
                    raise A2AError(
                        f"reading response from {current} failed: {exc}",
                        data={"reason": "transport"},
                    ) from exc
                result = self._rpc_result(resp.status_code, content, req_id, current)
                yield _normalize_stream_result(result)
                return
            if resp.status_code != 200:
                raise A2AError(
                    f"HTTP {resp.status_code} with an event stream",
                    code=ERR_INVALID_AGENT_RESPONSE,
                    data={"http_status": resp.status_code},
                )
            count = 0
            for event_name, data in self._iter_sse(resp, deadline):
                count += 1
                if count > self.max_stream_events:
                    raise A2AError(
                        f"stream exceeds {self.max_stream_events} events",
                        code=ERR_INVALID_AGENT_RESPONSE,
                        data={"reason": "too_many_events"},
                    )
                result = self._rpc_result(200, data.encode("utf-8"), req_id, current)
                if event_name == "error":  # an error event must carry an error object
                    raise A2AError(
                        "SSE error event without a JSON-RPC error",
                        code=ERR_INVALID_AGENT_RESPONSE,
                        data={"reason": "sse_error"},
                    )
                yield _normalize_stream_result(result)
        finally:
            resp.close()

    def _iter_sse(self, resp: requests.Response, deadline: float) -> Iterator[Tuple[str, str]]:
        """Yield ``(event_name, data)`` per SSE event (W3C framing), bounded.

        Lines end in CRLF, LF or CR; ``:`` lines are comments; ``data`` lines
        are joined with LF; a trailing event without its blank line is dropped
        (as the SSE spec says). The deadline watchdog shuts the socket down so
        a blocked read returns; the read uses ``read1`` so events are handed
        over as they arrive instead of after a full chunk.
        """
        fired = threading.Event()

        def _abort() -> None:
            fired.set()
            _shutdown_response(resp)

        watchdog = threading.Timer(max(0.0, deadline - time.monotonic()), _abort)
        watchdog.daemon = True
        watchdog.start()

        def timed_out() -> A2AError:
            return A2AError("event stream timed out", data={"reason": "timeout"})

        buf = bytearray()
        total = 0
        event_name = "message"
        data_lines: List[str] = []
        data_size = 0
        eof = False
        try:
            chunks = _raw_chunks(resp)
            while True:
                # Take every complete line out of ``buf``.
                while True:
                    hits = [i for i in (buf.find(b"\n"), buf.find(b"\r")) if i >= 0]
                    cut = min(hits) if hits else -1
                    if cut < 0:
                        if len(buf) > self.max_event_bytes:
                            raise A2AError(
                                f"SSE line exceeds {self.max_event_bytes} bytes",
                                code=ERR_INVALID_AGENT_RESPONSE,
                                data={"reason": "event_too_large"},
                            )
                        break
                    if buf[cut] == 13 and cut == len(buf) - 1 and not eof:
                        break  # a CR at the end may be the first half of CRLF
                    raw_line = bytes(buf[:cut])
                    skip = 2 if buf[cut] == 13 and cut + 1 < len(buf) and buf[cut + 1] == 10 else 1
                    del buf[: cut + skip]
                    try:
                        line = raw_line.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise A2AError(
                            "SSE stream is not valid UTF-8",
                            code=ERR_INVALID_AGENT_RESPONSE,
                            data={"reason": "invalid_utf8"},
                        ) from exc
                    if not line:
                        if data_lines:
                            yield event_name, "\n".join(data_lines)
                            if fired.is_set() or time.monotonic() > deadline:
                                raise timed_out()
                        event_name, data_lines, data_size = "message", [], 0
                        continue
                    if line.startswith(":"):
                        continue
                    field, _, value = line.partition(":")
                    if value.startswith(" "):
                        value = value[1:]
                    if field == "data":
                        data_size += len(raw_line)
                        if data_size > self.max_event_bytes:
                            raise A2AError(
                                f"SSE event exceeds {self.max_event_bytes} bytes",
                                code=ERR_INVALID_AGENT_RESPONSE,
                                data={"reason": "event_too_large"},
                            )
                        data_lines.append(value)
                    elif field == "event":
                        event_name = value
                if eof:
                    return
                if fired.is_set() or time.monotonic() > deadline:
                    raise timed_out()
                chunk = next(chunks, None)
                if fired.is_set() or time.monotonic() > deadline:
                    raise timed_out()
                if not chunk:
                    eof = True
                    continue
                total += len(chunk)
                if total > self.max_response_bytes:
                    raise A2AError(
                        f"event stream exceeds {self.max_response_bytes} bytes",
                        data={"reason": "response_too_large"},
                    )
                buf.extend(chunk)
        except A2AError:
            raise
        except Exception as exc:
            if fired.is_set() or time.monotonic() > deadline:
                raise timed_out() from exc
            raise A2AError(f"reading event stream failed: {exc}", data={"reason": "transport"}) from exc
        finally:
            watchdog.cancel()

    def stream_envelope(
        self,
        envelope: Dict[str, Any],
        *,
        known_keys: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Stream a (signed) Beacon envelope; same result dict as ``send_envelope``.

        The events are folded into one result (``_fold_stream``): the last
        Task, with later ``statusUpdate`` / ``artifactUpdate`` events for that
        task applied, or the Message. The reply envelope is then taken and
        bound exactly as in ``send_envelope`` (agent-role ``status.message``
        only; ``re`` must match our nonce; fresh ``ts``; not our own echo).
        The raw events are added under ``"events"``.
        """
        message = envelope_to_message(envelope)
        events = list(
            self.stream_message(message, extensions=[BEACON_EXTENSION_URI], timeout=timeout)
        )
        out = _bind_reply(envelope, _fold_stream(events), known_keys)
        out["events"] = events
        return out


def _positive(value: Any, name: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive number") from exc
    if not out > 0:  # also rejects NaN
        raise ValueError(f"{name} must be a positive number")
    return out


def _raw_chunks(resp: requests.Response) -> Iterator[bytes]:
    """Yield body bytes as soon as they arrive (de-chunked, Content-Encoding decoded).

    requests leaves ``raw.decode_content`` False, so ``read1`` must be asked to
    decode explicitly; otherwise a gzip-compressed event stream would reach
    the SSE parser as compressed bytes.
    """
    raw = resp.raw
    read1 = getattr(raw, "read1", None)
    if read1 is None:  # urllib3 < 2: no read1; small reads keep latency low
        for chunk in resp.iter_content(chunk_size=1024):
            yield chunk
        return
    while True:
        chunk = read1(_CHUNK, decode_content=True)
        if not chunk:
            return
        yield chunk


def _invalid_stream(message: str, **data: Any) -> A2AError:
    return A2AError(message, code=ERR_INVALID_AGENT_RESPONSE, data=data or None)


def _normalize_stream_result(result: Any) -> Dict[str, Any]:
    """Render one streamed ``result`` as a 1.0 StreamResponse dict.

    1.0: exactly one of ``STREAM_RESULT_KEYS`` holding an object. v0.3: a bare
    object with ``kind`` (``task`` / ``message`` / ``status-update`` /
    ``artifact-update``), converted to the 1.0 form (lowercase states and
    roles mapped; a v0.3 ``final`` flag on a status update is kept). A bare
    1.0 Task or Message without ``kind`` (lenient servers) is wrapped.
    """
    if not isinstance(result, dict):
        raise _invalid_stream("stream event result is not an object")
    keys = [k for k in STREAM_RESULT_KEYS if k in result]
    if len(keys) == 1 and len(result) == 1 and isinstance(result[keys[0]], dict):
        return {keys[0]: result[keys[0]]}
    kind = result.get("kind")
    if isinstance(kind, str):
        key = LEGACY_STREAM_KINDS.get(kind)
        if key is None:
            raise _invalid_stream(f"unknown stream event kind {kind!r}", kind=kind)
        obj = dict(result)
        obj.pop("kind", None)
        if key in ("task", "message"):
            return {key: _from_v03_result(result)}
        if key == "statusUpdate":
            status = obj.get("status")
            if isinstance(status, dict):
                obj["status"] = _from_v03_result({"id": "", "status": status})["status"]
            return {key: obj}
        artifact = obj.get("artifact")
        if isinstance(artifact, dict):
            artifact = dict(artifact)
            artifact.pop("kind", None)
            _from_v03_parts(artifact)
            obj["artifact"] = artifact
        return {key: obj}
    if isinstance(result.get("status"), dict) and "id" in result:
        return {"task": result}
    if "messageId" in result and "parts" in result:
        return {"message": result}
    raise _invalid_stream(
        "stream event is not a StreamResponse", keys=sorted(str(k) for k in result)[:20]
    )


def _fold_stream(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Fold StreamResponse events into the final Task (or the Message).

    A ``task`` event replaces the current Task; a ``statusUpdate`` /
    ``artifactUpdate`` must name that task and updates its status / artifacts.
    A ``message`` event ends the interaction (as in the official client).
    """
    task: Optional[Dict[str, Any]] = None
    for event in events:
        if "message" in event:
            return event["message"]
        if "task" in event:
            task = dict(event["task"])
            continue
        update = event.get("statusUpdate") or event.get("artifactUpdate")
        if not isinstance(update, dict):
            continue
        task_id = update.get("taskId")
        if task is None:
            if not isinstance(task_id, str) or not task_id:
                raise _invalid_stream("stream update before any Task names no taskId")
            task = {"id": task_id, "status": {}}
            if update.get("contextId"):
                task["contextId"] = update["contextId"]
        elif task_id != task.get("id"):
            raise _invalid_stream(
                "stream update is for another task", expected=task.get("id"), got=task_id
            )
        if "statusUpdate" in event:
            if isinstance(update.get("status"), dict):
                task["status"] = update["status"]
        else:
            artifact = update.get("artifact")
            if not isinstance(artifact, dict):
                continue
            arts = [a for a in (task.get("artifacts") or []) if isinstance(a, dict)]
            same = [a for a in arts if a.get("artifactId") == artifact.get("artifactId")]
            if update.get("append") and same:
                merged = dict(same[0])
                merged["parts"] = list(merged.get("parts") or []) + list(artifact.get("parts") or [])
                arts[arts.index(same[0])] = merged
            elif same:
                arts[arts.index(same[0])] = artifact
            else:
                arts.append(artifact)
            task["artifacts"] = arts
    if task is None:
        raise _invalid_stream("stream carried no Task or Message")
    return task


def _bind_reply(
    envelope: Dict[str, Any], result: Dict[str, Any], known_keys: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """Find, verify and bind the reply envelope in ``result`` (see ``send_envelope``)."""
    out: Dict[str, Any] = {
        "result": result,
        "reply_envelope": None,
        "reply_verified": False,
        "reply_agent_id": None,
        "reply_claimed_agent_id": None,
        "reply_signature": "absent",
        "reply_unbound_reason": None,
    }
    reply = extract_reply_envelope(result)
    if reply is None:
        return out
    try:
        verdict, used = _verify_envelope_lenient(reply, known_keys)
    except Exception:  # malformed reply must not crash the caller
        verdict, used = False, reply
    claimed = used.get("agent_id") if isinstance(used, dict) else None
    claimed = claimed if isinstance(claimed, str) and claimed else None
    out["reply_envelope"] = used
    out["reply_claimed_agent_id"] = claimed
    if verdict is True:
        unbound = _reply_unbound_reason(envelope, used)
        if unbound is not None:
            out["reply_signature"] = "unbound"
            out["reply_unbound_reason"] = unbound
            return out
        out["reply_verified"] = True
        out["reply_agent_id"] = claimed
        out["reply_signature"] = "valid"
    elif verdict is False:
        out["reply_signature"] = "invalid"
    else:
        out["reply_signature"] = "unverifiable"
    return out


def _shutdown_response(resp: Any) -> None:
    """Best effort: shut down the socket under ``resp`` so a blocked read returns."""
    try:
        conn = getattr(resp.raw, "connection", None) or getattr(resp.raw, "_connection", None)
        sock = getattr(conn, "sock", None)
        if sock is not None:
            sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    try:
        resp.close()
    except Exception:
        pass


def _reply_unbound_reason(
    sent: Dict[str, Any], reply: Dict[str, Any], *, now: Optional[float] = None
) -> Optional[str]:
    """Return why a signature-valid ``reply`` is not a reply to ``sent`` (or None).

    Pure check: it does not touch the shared nonce cache in ``guard``.
    """
    sent_nonce = sent.get("nonce") if isinstance(sent, dict) else None
    if not isinstance(sent_nonce, str) or not sent_nonce:
        return "request_has_no_nonce"
    reply_nonce = reply.get("nonce")
    if not isinstance(reply_nonce, str) or not reply_nonce:
        return "reply_has_no_nonce"
    if reply_nonce == sent_nonce:
        return "reply_is_request_echo"
    sent_agent = sent.get("agent_id")
    if isinstance(sent_agent, str) and sent_agent and reply.get("agent_id") == sent_agent:
        return "reply_from_sender"
    if reply.get("re") != sent_nonce:
        return "reply_re_mismatch"
    ts = reply.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return "reply_missing_ts"
    now_ts = time.time() if now is None else now
    if ts < now_ts - DEFAULT_MAX_AGE_S:
        return "reply_stale_ts"
    if ts > now_ts + DEFAULT_MAX_FUTURE_SKEW_S:
        return "reply_future_ts"
    return None


__all__ = ["A2AClient", "A2AError", "ERR_CLIENT"]
