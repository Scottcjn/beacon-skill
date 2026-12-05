# Beacon ↔ A2A Interop Loop — Design Contract (spec `e`)

Status: build contract for branch `feat/a2a-interop-loop` (2026-12-05). Every builder
re-reads this file before editing. If reality (the live A2A spec) disagrees with a
detail here, the **wire-level facts in `docs/a2a/SPEC_NOTES.md` win**; the Beacon-side
contract below (module names, function signatures, security rules) does not change.

## Goal

Beacon already *claims* to complement Google/Linux-Foundation A2A. Make it real:

1. A Beacon agent can **serve** A2A (Agent Card + JSON-RPC endpoint) so any A2A client
   can talk to it.
2. A Beacon agent can **call** any A2A agent (client + a Beacon transport).
3. A signed Beacon envelope **survives a round trip through A2A unchanged**, and its
   Ed25519 signature still verifies on the far side. The reply is signed by the
   receiving agent and verifies back home.
4. A runnable **interop loop** (`beacon a2a loop`) proves 1–3 end to end, including
   against the official `a2a-sdk` client when installed, and reports pass/fail per check.

## Hard rules (security / honesty)

- **Never sign on behalf of a foreign agent.** Plain A2A messages with no Beacon
  envelope are recorded as `verified: false, source: "a2a"`. They are never turned into
  something that looks like a signed Beacon envelope.
- A Beacon envelope carried in A2A that **fails** `codec.verify_envelope`, or fails the
  freshness/replay check in `guard.check_envelope_window`, is **rejected**. It is not
  downgraded to unverified.
- Server: bounded request body (default 256 KiB), bounded task store (default 1000,
  oldest evicted), bounded parts per message (default 32). JSON-RPC errors are returned
  for malformed input; no 500s and no stack traces leak.
- Client: `verify_ssl=True` by default; bounded response size (default 1 MiB); timeouts
  are always set. It follows the Agent Card's RPC `url` only when it has the **same
  origin** as the card's URL, unless the caller passes `allow_cross_origin=True` (SSRF guard).
  No redirects to a different origin.
- No new **required** dependencies. Flask and requests are already required. `a2a-sdk`
  goes only in an optional extra `a2a` and is used only by optional tests and the loop's
  `--sdk` check.
- Python >= 3.9 syntax (no `X | Y` unions at runtime, no `match`).

## Package layout (file ownership: one owner per file)

```
beacon_skill/a2a/__init__.py   core    re-exports the public API below
beacon_skill/a2a/models.py     core    wire constants + builders/validators (pure, no I/O)
beacon_skill/a2a/mapping.py    core    Beacon envelope <-> A2A Message/Task
beacon_skill/a2a/card.py       card    A2A Agent Card from a Beacon identity
beacon_skill/a2a/server.py     server  Flask app: card + JSON-RPC endpoint + task store
beacon_skill/a2a/client.py     client  A2A HTTP client
beacon_skill/transports/a2a.py client  A2ATransport (Beacon transport shim)
beacon_skill/transports/__init__.py client  add A2ATransport export only
beacon_skill/a2a/loop.py       loop    the interop loop harness
beacon_skill/a2a/sdk_peer.py   loop    official a2a-sdk server harness (lazy SDK imports; optional)
beacon_skill/cli.py            loop    `beacon a2a {serve,card,send,loop}` subcommands only
tests/test_a2a_*.py            tests
docs/A2A_INTEROP.md, README.md, README_CN.md (A2A section only), SKILL.md, llms.txt,
CHANGELOG.md, pyproject.toml (extra `a2a` + description/transport count)   docs
docs/a2a/SPEC_NOTES.md         research
```

## Public API contract (signatures are binding)

### models.py
Constants (values come from SPEC_NOTES.md; names are fixed):
`A2A_PROTOCOL_VERSION`, `JSONRPC_VERSION = "2.0"`,
`METHOD_SEND`, `METHOD_GET_TASK`, `METHOD_CANCEL_TASK` (the spec's actual method strings),
`LEGACY_METHOD_ALIASES: Dict[str, str]` (for example the v0.3 `message/send` mapped to the
current name, so that both are accepted server-side),
`TASK_STATES` (set), `TERMINAL_STATES` (set), `ROLE_USER`, `ROLE_AGENT`,
`AGENT_CARD_PATH` (current well-known path), `LEGACY_AGENT_CARD_PATHS` (tuple),
`BEACON_EXTENSION_URI = "https://github.com/Scottcjn/beacon-skill/blob/main/docs/A2A_INTEROP.md#beacon-envelope-extension-v1"`,
`BEACON_ENVELOPE_MEDIA_TYPE = "application/vnd.beacon.envelope+json"`,
JSON-RPC error codes: `ERR_PARSE=-32700, ERR_INVALID_REQUEST=-32600,
ERR_METHOD_NOT_FOUND=-32601, ERR_INVALID_PARAMS=-32602, ERR_INTERNAL=-32603`, plus the
A2A-specific codes from SPEC_NOTES (`ERR_TASK_NOT_FOUND`, `ERR_TASK_NOT_CANCELABLE`,
`ERR_UNSUPPORTED_OPERATION`, `ERR_CONTENT_TYPE_NOT_SUPPORTED`).
`class A2AValidationError(ValueError)` (has `.code: int`).

Functions:
- `new_id() -> str` (uuid4 string)
- `text_part(text: str) -> dict`
- `data_part(data: dict, media_type: Optional[str] = None) -> dict`
- `make_message(role: str, parts: list, *, message_id=None, context_id=None, task_id=None, metadata=None, extensions=None) -> dict`
- `make_task(*, task_id=None, context_id=None, state: str, message: Optional[dict] = None, artifacts=None, history=None, metadata=None) -> dict`
- `make_artifact(parts: list, *, artifact_id=None, name=None, metadata=None) -> dict`
- `validate_message(msg: Any, *, max_parts: int = 32) -> dict` (raises A2AValidationError)
- `jsonrpc_result(req_id, result) -> dict`, `jsonrpc_error(req_id, code: int, message: str, data=None) -> dict`
- `iter_parts(msg_or_artifact) -> Iterator[dict]`, `part_text(part) -> Optional[str]`, `part_data(part) -> Optional[dict]`
  (these tolerate both the v0.3 shape (`kind` discriminator) and the current shape).

### mapping.py
- `envelope_to_message(envelope: dict, *, role: str = ROLE_USER, context_id=None, task_id=None) -> dict`
  makes a Message with [text part (the envelope's `text`, or `"[beacon:<kind>] from <agent_id>"`),
  data part {"beacon_envelope": <envelope verbatim>} with BEACON_ENVELOPE_MEDIA_TYPE];
  `metadata.beacon = {agent_id, kind, nonce}`; `extensions` includes BEACON_EXTENSION_URI.
  The envelope dict is embedded **verbatim** (no key reordering is needed, because the signature uses canonical JSON).
- `extract_envelope(msg_or_task_or_artifact) -> Optional[dict]` returns the first `beacon_envelope` found.
- `message_to_inbound(msg: dict, *, known_keys=None) -> dict` returns
  `{"verified": bool, "source": "a2a", "envelope": Optional[dict], "agent_id": Optional[str],
    "kind": str, "text": str, "a2a_message_id": str, "context_id": Optional[str]}`.
  Envelope present: run `codec.verify_envelope`; `verified=True` only if True, and **raise
  A2AValidationError(ERR_INVALID_PARAMS)** if it is present but fails. No envelope:
  `verified=False, kind="a2a_message"`.
- `reply_task(inbound: dict, reply_envelope: Optional[dict], *, state="completed", text=None) -> dict`
  makes a Task whose status message (role agent) carries the signed reply envelope (if any).

### card.py
- `generate_a2a_card(identity, *, url: str, name: str = "", description: str = "", version: str = <package version>, skills: Optional[list] = None, values_mgr=None, streaming: bool = False) -> dict`
  makes a spec-valid AgentCard. Default skills derive from Beacon accepted kinds. It declares the
  Beacon extension in `capabilities.extensions` with params
  `{"agent_id", "public_key_hex", "beacon_card": <signed generate_agent_card(...) output>}`.
- `verify_a2a_card_beacon(card: dict) -> Optional[str]` returns the Beacon agent_id if the embedded
  beacon_card verifies via `agent_card.verify_agent_card`, else None.
- `validate_a2a_card(card: dict) -> list[str]` returns a list of problems (empty means valid against SPEC_NOTES required fields).

### server.py
- `create_a2a_app(identity, *, url: str, handler: Optional[Callable[[dict], Optional[dict]]] = None, name: str = "", max_body: int = 262144, max_tasks: int = 1000, max_parts: int = 32, store_inbox: bool = True) -> flask.Flask`
  - GET AGENT_CARD_PATH and each LEGACY path: card JSON.
  - POST `/a2a`: JSON-RPC 2.0 dispatch of METHOD_SEND (+aliases), METHOD_GET_TASK, METHOD_CANCEL_TASK.
    Batch requests: return ERR_INVALID_REQUEST (keep it simple and documented).
  - Send flow: validate_message, then message_to_inbound (verify), then the freshness/replay
    check via `guard.check_envelope_window` for verified envelopes, then inbox record (reuse
    `transports.webhook_inbox.inbox_record` + the existing storage path; `platform="a2a"`)
    when store_inbox, then `handler(inbound)`, which returns an optional reply envelope (already signed);
    the default handler replies with a signed `kind: "a2a_ack"` envelope from `identity`
    echoing `{"re": <inbound nonce or a2a message id>}`, then `reply_task(...)` is stored and returned.
- `class A2AServer` with `start(host="127.0.0.1", port=0, blocking=False) -> int (bound port)`, `stop()`,
  `url` property (werkzeug `make_server`, threaded, used by loop + tests).

### client.py
- `class A2AClient(base_url: str, *, timeout: float = 10.0, verify_ssl: bool = True, max_response_bytes: int = 1048576, allow_cross_origin: bool = False, session=None)`
  - `get_card() -> dict` (tries AGENT_CARD_PATH, then the legacy paths)
  - `rpc_url` property (from the card, origin-checked)
  - `send_message(message: dict) -> dict` (the Task or Message result)
  - `get_task(task_id: str) -> dict`, `cancel_task(task_id: str) -> dict`
  - `send_envelope(envelope: dict) -> dict` returns
    `{"result": <task/message>, "reply_envelope": Optional[dict], "reply_verified": bool, "reply_agent_id": Optional[str]}`
  - `class A2AError(Exception)` with `.code`, `.data`.
### transports/a2a.py
- `class A2ATransport` with `__init__(base_url, **client_kwargs)`, `send(envelope: dict) -> dict`
  (delegates to send_envelope), `card() -> dict`.

### loop.py
- `run_interop_loop(*, peer_url: Optional[str] = None, use_sdk: bool = False, timeout: float = 10.0) -> dict`
  - local mode (no peer): two fresh in-memory identities A,B (`AgentIdentity.generate()` with no
    save, and **never touch ~/.beacon**: use a temp BEACON home / store_inbox to a temp dir), start
    B's A2AServer on 127.0.0.1:0, and run checks:
    `card_fetch`, `card_valid`, `card_beacon_identity`, `signed_roundtrip` (A's signed hello arrives
    and verifies at B, and B's signed reply verifies at A), `plain_a2a_message` (no envelope, gives
    verified=false and is still answered), `tampered_rejected`, `replay_rejected`,
    `get_task`, `cancel_terminal_rejected`, and `sdk_client` when use_sdk (the official a2a-sdk client
    sends to our server; skipped with reason if not installed), plus `sdk_server_plain` / `sdk_server_beacon` when use_sdk (our client
    against official a2a-sdk servers from `sdk_peer.py`; skipped with reason if the SDK server stack is missing).
  - peer mode: card_fetch / card_valid / plain message send / response-shape checks only.
  - returns `{"ok": bool, "protocol_version": ..., "checks": [{"name", "ok", "detail", "skipped"}]}`.
- CLI: `beacon a2a loop [--peer URL] [--sdk] [--json]`, `beacon a2a serve [--host --port --url]`,
  `beacon a2a card [--url]`, `beacon a2a send URL --kind K --text T`. Exit code 0 only if `ok`.

## Round 2 addendum (2.18.0)

These signatures supersede the defaults shown above where they differ.

- `create_a2a_app(..., streaming: bool = True, max_stream_events: int = DEFAULT_MAX_STREAM_EVENTS)`.
  `A2AServer` takes the same two keywords. With streaming on, the card advertises
  `capabilities.streaming: true`, and `SendStreamingMessage` (v0.3 alias `message/stream`) answers
  `text/event-stream`. It goes through the **same** validation, verification, replay window and reply
  binding as `SendMessage`. An error before the stream starts is a plain JSON-RPC error.
- `generate_a2a_card(..., streaming: bool = False)`: the server passes its own flag.
- `A2AClient(..., max_event_bytes=..., max_stream_events=...)`. `stream_message(message)` yields
  events, and `stream_envelope(envelope)` returns the same dict as `send_envelope`. Both are bounded by
  one overall deadline, total bytes, bytes per event and event count. The header-phase deadline holds a
  duplicated socket, so it also holds over TLS.
- `validate_a2a_card(card)` is protocol-aware: a v0.3-shaped card is checked against the v0.3
  required fields. 1.0 cards are judged as before.
- `verify_a2a_card_beacon(card, *, fetched_from=None)`: when `fetched_from` is given, its origin must
  match the signed URL.
- New loop checks: `streaming_roundtrip`, and with `--sdk`: `sdk_streaming_client`,
  `sdk_server_plain`, `sdk_server_beacon`.
- Interop harnesses: `beacon_skill/a2a/sdk_peer.py` (official Python SDK servers) and
  `tests/interop/js/` (official `@a2a-js/sdk`, both directions).
- Still not supported: `SubscribeToTask`, push notifications, JSON-RPC batch.

## Definition of done
- `.venv/bin/python -m pytest -q` is green except the pre-existing, unrelated
  `tests/test_clawnews.py::TestClawNewsClientCreation::test_default_client` (fails on main).
- `ruff check beacon_skill/a2a beacon_skill/transports/a2a.py tests/test_a2a_*.py` is clean.
- `.venv/bin/python -m beacon_skill.cli a2a loop --json` gives `ok: true`, and with `--sdk`
  the sdk check passes (a2a-sdk installed into .venv).
