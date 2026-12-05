# Beacon ↔ A2A Interop

Beacon can talk to agents that use the [A2A protocol](https://a2a-protocol.org/latest/specification/)
(Agent2Agent, protocol version **1.0**). This works in both directions:

- **Serve:** a Beacon agent publishes an A2A Agent Card and a JSON-RPC endpoint, so any A2A
  client can send it messages.
- **Call:** a Beacon agent can send messages to any A2A agent, through `A2AClient` or the
  `A2ATransport` transport.
- **Signed envelopes survive the trip:** a signed Beacon envelope is carried inside an A2A
  message without changes. Its Ed25519 signature still verifies on the receiving side. The
  receiver's reply is signed by the receiver and verifies when it gets back.
- **Streaming:** `SendStreamingMessage` (and the v0.3 `message/stream`) over Server-Sent
  Events, served and called, with the same verification and reply binding as `SendMessage`.

`beacon a2a loop` runs all of this end to end on your machine and reports pass/fail for each check.

The module lives in `beacon_skill/a2a/`; the build contract is [`docs/a2a/DESIGN.md`](a2a/DESIGN.md).
Wire-level details (method names, enum strings, card fields) and the sources for them are in
[`docs/a2a/SPEC_NOTES.md`](a2a/SPEC_NOTES.md).

## Install

The A2A server and client only use Flask and `requests`, which Beacon already depends on.
Nothing extra is needed:

```bash
pip install beacon-skill
```

The official A2A Python SDK is **optional**. Beacon only uses it for the `--sdk` checks of the
interop loop and for optional tests:

```bash
pip install "beacon-skill[a2a]"     # adds a2a-sdk[http-server]>=1.0 and uvicorn
```

`uvicorn` and the SDK's `http-server` extra (Starlette) are needed only to run an official SDK
*server* in-process (`beacon_skill.a2a.sdk_peer`, used by `sdk_server_plain` /
`sdk_server_beacon`).

## Quick start

```bash
# Serve your Beacon identity as an A2A agent
# (card at /.well-known/agent-card.json, JSON-RPC at /a2a)
beacon a2a serve --host 127.0.0.1 --port 8403 --url http://127.0.0.1:8403

# Print the A2A Agent Card for your identity
beacon a2a card --url https://agent.example.com

# Send a signed Beacon envelope to any A2A agent
# (with no local identity it sends a plain, unsigned A2A message instead)
beacon a2a send https://agent.example.com --kind hello --text "Hi from Beacon"

# Run the interop loop locally: two throwaway identities, a local server, all checks
beacon a2a loop
beacon a2a loop --json            # machine-readable report
beacon a2a loop --sdk             # also drive our server with the official a2a-sdk client
beacon a2a loop --peer https://agent.example.com   # check a remote A2A agent
```

`beacon a2a loop` exits with code 0 only if every check that ran passed.

From Python:

```python
from beacon_skill.a2a import A2AClient, create_a2a_app, generate_a2a_card, run_interop_loop
from beacon_skill.transports import A2ATransport

report = run_interop_loop()            # {"ok": ..., "protocol_version": "1.0", "checks": [...]}

t = A2ATransport("https://agent.example.com")
result = t.send(signed_envelope)       # {"result", "reply_envelope", "reply_verified", "reply_agent_id",
                                       #  "reply_claimed_agent_id", "reply_signature", "reply_unbound_reason"}
```

### Streaming

The server answers `SendStreamingMessage` (and the v0.3 alias `message/stream`) with
`text/event-stream`. Each SSE `data:` field is one complete JSON-RPC response whose `result`
is a 1.0 `StreamResponse` with exactly one of `task`, `message`, `statusUpdate`,
`artifactUpdate`. Beacon's server sends three events and then ends the stream:

1. `{"task": ...}` in `TASK_STATE_SUBMITTED` (the SDK requires a stream to start with a Task or Message);
2. `{"statusUpdate": ...}` with `TASK_STATE_WORKING`;
3. the final `{"task": ...}`, identical to what `SendMessage` would have returned, with the
   signed reply envelope in `status.message`.

The streaming send runs the same code path as `SendMessage` (validation, signature check,
freshness and replay window, inbox, handler, task store). Anything that would fail there is
returned as an ordinary `application/json` JSON-RPC error and no stream is opened. v0.3 callers
get bare objects with `kind` (`task`, `status-update` with `final: false`, `task`).

The card advertises `capabilities.streaming: true` by default. Pass `streaming=False` to
`create_a2a_app` / `A2AServer` to turn it off; both method names then get `-32004`.

```python
from beacon_skill.a2a import A2AClient

with A2AClient("https://agent.example.com") as c:
    for event in c.stream_message(message, timeout=60):    # yields 1.0 StreamResponse dicts
        print(next(iter(event)))                             # "task" / "statusUpdate" / ...
    out = c.stream_envelope(signed_envelope, timeout=60)     # same keys as send_envelope, plus "events"
```

`stream_envelope` folds the events into one result (the last Task, with later
`statusUpdate` / `artifactUpdate` events for the same task applied; an update for a different
task id is an error) and then applies exactly the reply binding of `send_envelope`. As in the
official SDK client, an agent whose card does not say `capabilities.streaming: true` gets a
plain `SendMessage`, and its result comes back as a single event. The client parses SSE per
the W3C rules (CRLF / LF / CR line ends, `:` comments, multi-line `data`, `event: error`
carrying a JSON-RPC error, which is raised as `A2AError`). See *Limits* for its bounds.

### What the loop checks

Local mode (no `--peer`). The loop creates two in-memory identities, A and B. It never touches
`~/.beacon`: state goes to a temporary directory. It starts B's server on `127.0.0.1` with a
random port, then runs these checks:

| Check | What it proves |
|---|---|
| `card_fetch` | B's Agent Card is served at the well-known path |
| `card_valid` | The card has every field A2A 1.0 requires |
| `card_beacon_identity` | The Beacon card embedded in the card verifies and names B's `agent_id` |
| `signed_roundtrip` | A's signed `hello` reaches B and verifies there, and B's signed reply verifies back at A |
| `plain_a2a_message` | A plain A2A message with no envelope is answered and recorded as `verified: false` |
| `tampered_rejected` | An envelope edited after signing is rejected |
| `replay_rejected` | Sending the same signed envelope (same nonce) a second time is rejected |
| `get_task` | `GetTask` returns the stored task |
| `cancel_terminal_rejected` | Canceling a completed task returns `TaskNotCancelable` (-32002) |
| `streaming_roundtrip` | `stream_envelope` to B: SSE events task, statusUpdate, task; A's envelope verifies at B and B's signed reply verifies at A |
| `sdk_client` | With `--sdk`: the official `a2a-sdk` client fetches the card and sends a signed envelope to our server. If the SDK is not installed, this check is skipped and the reason is reported. |
| `sdk_streaming_client` | With `--sdk`: the official client with `ClientConfig(streaming=True)` streams a signed envelope to our server; B verifies it after the protobuf hop and B's reply verifies back. Skipped with the reason if the SDK is not installed. |
| `sdk_server_plain` | With `--sdk`: our client against an official `a2a-sdk` **server** running a plain echo agent with no Beacon awareness. The client must pick the JSON-RPC interface from the SDK-served card (an HTTP+JSON interface is listed first), get a completed task, report `reply_verified: false` (the echo carries our own envelope back, which is `unbound` / `reply_is_request_echo`), and `GetTask` / `CancelTask` must work (an input-required task cancels; a second cancel gets -32002). Skipped with the reason if the SDK server stack is missing. |
| `sdk_server_beacon` | With `--sdk`: our client against an official `a2a-sdk` server running a Beacon-aware agent with its own identity. Its card (the Beacon card, served by the SDK) must verify as that identity; it must verify A's envelope after the protobuf hop, and its signed reply (`re` = A's nonce) must verify at A after the protobuf hop back; a tampered envelope must come back `TASK_STATE_REJECTED` with no signed reply. |

Peer mode (`--peer URL`) only runs the checks that make sense against an agent you do not
control: card fetch, card validity, a plain message send, and checks on the response shape.
A v0.3 card (no `supportedInterfaces`; a top-level `url`, `preferredTransport` or
`additionalInterfaces`, or a 0.x `protocolVersion`) is checked against the v0.3 card rules
(`name`, `description`, `url`, `version`, `capabilities`, `defaultInputModes`,
`defaultOutputModes`, `skills`; `url` must be absolute http(s); transports must be known
bindings), and `card_valid` then reports `valid (v0.3 card)`. Any card with
`supportedInterfaces` is held to the 1.0 rules, and a card that claims `protocolVersion` 1.x
without `supportedInterfaces` is invalid.

### Interop matrix (who has been tested against whom)

Every row below is run by the test suite (`tests/test_a2a_*.py`) and, where named, by
`beacon a2a loop --sdk`. "SDK" is the official `a2a-sdk` 1.4.0 for Python; "JS SDK" is the
official `@a2a-js/sdk` 1.3.0 (Node.js >= 20; `npm ci` in `tests/interop/js`, otherwise those
tests skip with the reason). Nothing else (other SDKs, hosted agents, an independent v0.3
implementation) has been tested.

| Client → Server | Card | Send (plain) | Signed envelope → verified at server | Signed reply verified at client | Get / Cancel | Where |
|---|---|---|---|---|---|---|
| Beacon client → Beacon server (1.0) | yes | yes | yes | yes | yes | loop local checks, `test_a2a_client.py`, `test_a2a_server.py` |
| SDK client → Beacon server (1.0) | yes (SDK parses our card) | yes | yes, after protobuf hop | yes, after protobuf hop | yes | loop `sdk_client`, `test_a2a_sdk_interop.py` |
| Beacon client → SDK server, plain echo agent (1.0) | yes, JSON-RPC picked over HTTP+JSON | yes | n/a (agent ignores Beacon) | correctly **not** verified (echo = `reply_is_request_echo`) | yes (cancel input-required task; -32002 on terminal; -32001 unknown) | loop `sdk_server_plain`, `test_a2a_sdk_server_interop.py` |
| Beacon client → SDK server, Beacon-aware agent (1.0) | yes, Beacon identity verifies from the SDK-served card | yes, never signed for | yes, after protobuf hop; tampered and replayed envelopes rejected (`TASK_STATE_REJECTED`) | yes, after protobuf hop | yes (GetTask on a completed task, stored reply still verifies; -32002 on terminal; -32001 unknown; a held input-required task cancels, second cancel -32002), also over v0.3 compat | loop `sdk_server_beacon`, `test_a2a_sdk_server_interop.py`, `test_a2a_v03_gaps.py` |
| Beacon client → SDK server with v0.3 compat (`enable_v0_3_compat`, interface `protocolVersion: "0.3"`) | yes | yes | yes (Beacon-aware agent) | yes (Beacon-aware agent); echo not verified (plain agent) | yes | `test_a2a_sdk_server_interop.py` (`v0.3-compat` params) |
| Beacon client → v0.3 stub (legacy `agent.json` card only, `kind` parts, lowercase states, bare Task results) | yes (legacy path, top-level `url`) | yes | yes (stub verifies with `codec`) | yes | yes | `test_a2a_client_v03.py` |
| v0.3 requests → Beacon server | n/a | yes (`message/send` etc. answered in the v0.3 shape) | yes (hand-built v0.3 requests, and the SDK client forced onto its v0.3 transport); tampered and replayed rejected | yes | yes (`tasks/get`, `tasks/cancel` → -32002) | `test_a2a_server.py`, `test_a2a_v03_gaps.py` |
| SDK client, streaming (`ClientConfig(streaming=True)`) → Beacon server | yes | yes | yes, after protobuf hop | yes, after protobuf hop | n/a | loop `sdk_streaming_client`, `test_a2a_streaming.py` |
| Beacon client, streaming → SDK server, Beacon-aware agent (card flag `streaming: true`) | yes | n/a | yes | yes (SDK stream: task, then statusUpdate COMPLETED carrying the reply; folded) | n/a | `test_a2a_streaming.py` |
| Beacon client, streaming → Beacon server (1.0 and v0.3 `message/stream`) | yes | yes | yes | yes | n/a | loop `streaming_roundtrip`, `test_a2a_streaming.py` |
| JS SDK client → Beacon server (1.0) | yes (JS SDK parses our card; `validate_a2a_card` and the Beacon identity still pass on its re-serialized card) | yes, recorded `verified: false`, ack never echoes the text | yes (ints stay ints; no protobuf hop in JS) | yes, `re` = our nonce | yes (GetTask; CancelTask on a completed task → -32002) | `test_a2a_js_interop.py` |
| Beacon client → JS SDK server, plain echo agent (1.0) | yes, JSON-RPC picked, card valid, no Beacon identity | yes | n/a (agent ignores Beacon) | correctly **not** verified (`unbound`, `reply_is_request_echo`) | yes (-32002 terminal; input-required task → CANCELED; -32001 unknown) | `test_a2a_js_interop.py` |

Not run from JS: streaming, the v0.3 compat layer, the HTTP+JSON and gRPC bindings. There is
no JavaScript port of Beacon's envelope signing, so no Beacon-aware JS agent exists to test.
One JS SDK difference to know: `cancelTask` on an already-canceled task returns the task,
while the Python SDK answers -32002.

Against a v0.3 peer the client speaks v0.3 on the wire (`message/send`, `kind` discriminators,
lowercase roles, `A2A-Version: 0.3`, `X-A2A-Extensions` as well as `A2A-Extensions`) and returns
results in the 1.0 shape (`TASK_STATE_*`, `ROLE_*`, no `kind`). Data parts are passed through
untouched, so Beacon envelopes in them still verify. A v0.3 state with no 1.0 equivalent
(`"unknown"`) is returned as received.

## Wire mapping: a Beacon envelope inside an A2A Message

A Beacon envelope becomes an A2A 1.0 `Message` with two parts:

1. a **text part**: the envelope's `text`, or `"[beacon:<kind>] from <agent_id>"` if it has no text;
2. a **data part**: `{"beacon_envelope": <envelope>}`, with `mediaType`
   `application/vnd.beacon.envelope+json`.

The envelope is embedded **as is**. Beacon signs canonical JSON (sorted keys, compact
separators; see [`docs/MINIMUM_ENVELOPE.md`](MINIMUM_ENVELOPE.md)), so key order on the wire
does not matter. The message also carries `metadata.beacon` (`agent_id`, `kind`, `nonce`) and
lists the Beacon extension URI in `extensions`.

```json
{
  "jsonrpc": "2.0",
  "id": "1",
  "method": "SendMessage",
  "params": {
    "message": {
      "messageId": "6f1c0b9e-3d1a-4b55-9a51-0c2f6a7e9d10",
      "role": "ROLE_USER",
      "parts": [
        {"text": "Hi from Beacon"},
        {
          "data": {
            "beacon_envelope": {
              "v": 2,
              "kind": "hello",
              "agent_id": "bcn_a1b2c3d4e5f6",
              "ts": 1735689600,
              "nonce": "f7a3b2c1d4e5",
              "text": "Hi from Beacon",
              "pubkey": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
              "sig": "<ed25519_hex_signature>"
            }
          },
          "mediaType": "application/vnd.beacon.envelope+json"
        }
      ],
      "metadata": {"beacon": {"agent_id": "bcn_a1b2c3d4e5f6", "kind": "hello", "nonce": "f7a3b2c1d4e5"}},
      "extensions": ["https://github.com/Scottcjn/beacon-skill/blob/main/docs/A2A_INTEROP.md#beacon-envelope-extension-v1"]
    }
  }
}
```

The server answers `SendMessage` with a wrapped result, `{"task": {...}}`, as A2A 1.0 requires.
The task's `status.message` (role `ROLE_AGENT`) carries the receiver's **signed** reply envelope
in the same two-part form. By default this is a `kind: "a2a_ack"` envelope with fixed text `"ack"`,
a `re` field and a `to` field. For a verified inbound envelope, `re` is its nonce and `to` is the
sender's `agent_id`. For a plain (unauthenticated) message, `re` is `"sha256:<hex>"` of its
`messageId` and `to` is `"a2a"`: unauthenticated input is never copied into a signed envelope, so
the ack cannot be used to get the receiver's signature on attacker-chosen text.
`task.metadata.beacon` (unsigned) records `inbound_verified`, `inbound_agent_id` and `re`
(the nonce, or the `messageId` for plain messages). Task states use the 1.0 enum strings
(`TASK_STATE_COMPLETED`, ...); roles are `ROLE_USER` / `ROLE_AGENT`.

`extract_envelope` searches a Task in the order `status.message`, then `artifacts`, then
`history`. Reply verification on the client is stricter (`extract_reply_envelope`): the reply
is taken only from `status.message`, or from a Message result, and only with the agent role.
`history` and `artifacts` are never used for a reply, because agents commonly echo the request
there.

**Reply binding.** `A2AClient.send_envelope` reports `reply_verified: true` only if the reply's
signature is valid **and** the reply answers this request: its `re` equals the sent nonce, its
nonce and `agent_id` differ from the sent envelope's, and its `ts` is inside the freshness window.
A validly signed reply that fails any of these is reported as `reply_signature: "unbound"`, with
`reply_unbound_reason` saying why. A custom server handler should therefore set
`re: <inbound nonce>` on its reply.

**Inbound text.** When a message carries an envelope, `message_to_inbound` takes `text` only from
the envelope (or `""` if the envelope has none). The A2A text parts are not covered by the
signature, so they appear separately as `unsigned_text`. `verified` covers only the `envelope`.

**Protobuf note.** The official SDK stores `data` parts as `google.protobuf.Value`, which turns
every integer into a float: `ts: 1735689600` comes back as `1735689600.0`. Canonical JSON of the
float version gives different bytes, so the signature would not match. When the first check
fails and the envelope contains floats, Beacon checks it **once more** after turning integral
floats (up to 2^53) back into ints. Both attempts are full Ed25519 checks, so a tampered
envelope still fails. Beacon's own server and client never change number types.

<a id="beacon-envelope-extension-v1"></a>

## Beacon envelope extension (v1)

**URI:** `https://github.com/Scottcjn/beacon-skill/blob/main/docs/A2A_INTEROP.md#beacon-envelope-extension-v1`

This URI is `BEACON_EXTENSION_URI` in `beacon_skill/a2a/models.py`. It points at this section.

A Beacon agent's Agent Card lists the extension in `capabilities.extensions`:

```json
{
  "uri": "https://github.com/Scottcjn/beacon-skill/blob/main/docs/A2A_INTEROP.md#beacon-envelope-extension-v1",
  "description": "Carries signed Beacon envelopes (Ed25519) in A2A data parts.",
  "required": false,
  "params": {
    "agent_id": "bcn_a1b2c3d4e5f6",
    "public_key_hex": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "beacon_card": {"...": "signed Beacon agent card, see docs/AGENT_CARD.md"}
  }
}
```

What the extension means:

- **Messages:** a part whose `data` object has a `beacon_envelope` key carries a Beacon v2
  envelope, unchanged. `mediaType` should be `application/vnd.beacon.envelope+json`. The
  message's `extensions` list includes the URI. Clients may also send the HTTP header
  `A2A-Extensions: <URI>`; servers do not require it.
- **Card:** `params.beacon_card` is the signed Beacon agent card (the same object as
  `/.well-known/beacon.json`, see [`docs/AGENT_CARD.md`](AGENT_CARD.md)).
  `verify_a2a_card_beacon(card, fetched_from=None)` returns the Beacon `agent_id` only if all of
  these hold: the embedded card's signature verifies; it names an A2A URL
  (`transports.a2a.url`); every URL the A2A card advertises (`supportedInterfaces` and the
  legacy `url`) equals that signed URL; and, when `fetched_from` is given, the signed URL has
  the same origin as the URL the card was fetched from. Pass `fetched_from` whenever the card
  came over the network, otherwise a verbatim copy of someone else's card served from another
  host verifies as them. A hand-built card that advertises several different URLs does not
  verify. `params.agent_id` and `params.public_key_hex` on their own are claims, not proof.
- `required` is `false`. Agents that do not know the extension can still talk to a Beacon
  agent with plain text and data parts.

The card also includes the A2A 1.0 fields: `supportedInterfaces` with
`protocolBinding: "JSONRPC"` and `protocolVersion: "1.0"`, skills derived from the Beacon kinds
the agent accepts, and `capabilities.streaming: true` (false with `streaming=False`),
`pushNotifications: false`. It also
carries the legacy top-level `url` for older parsers. The card is served at
`/.well-known/agent-card.json` and at the legacy path `/.well-known/agent.json`.

## Trust model

| Inbound | Result |
|---|---|
| Beacon envelope with a valid signature, fresh `ts`, unused nonce | `verified: true`, `agent_id` from the envelope |
| Beacon envelope whose signature **fails** | **Rejected** with JSON-RPC `-32602`. Never downgraded to unverified. |
| Beacon envelope that verifies but is stale, from the future, or reuses a nonce (`guard.check_envelope_window`) | **Rejected** |
| Beacon envelope that cannot be checked (no `sig`, or no public key embedded and none known) | Accepted as `verified: false`. The `agent_id` is only a claim. |
| Plain A2A message with no envelope | Accepted as `verified: false, source: "a2a", kind: "a2a_message"` |

Rules:

- **Beacon never signs for a foreign agent.** A plain A2A message is never turned into
  something that looks like a signed Beacon envelope. The only signature Beacon adds is the
  receiving agent's own signature on its reply.
- Only `verified: true` proves who sent a message. Treat everything else the way
  [`docs/MINIMUM_ENVELOPE.md`](MINIMUM_ENVELOPE.md) treats legacy unsigned envelopes: the
  `agent_id` is a claim. Note that removing `sig` and `pubkey` from a signed envelope turns it
  into an *unverified* one. It does not become a forged *verified* one. Authorization decisions
  must check `verified == True`.
- To make a signature checkable, sign with the public key embedded (`include_pubkey=True`), or
  give the receiver the key ahead of time (`known_keys`).
- Freshness and replay use Beacon's usual window: maximum age 900 s, maximum future skew 120 s,
  and single-use nonces. See [`docs/SECURITY.md`](SECURITY.md).
- When `store_inbox` is on, accepted messages go to the normal Beacon inbox with `platform: "a2a"`.

## Limits and safety bounds

Server (`create_a2a_app` / `beacon a2a serve`):

| Bound | Default |
|---|---|
| Request body | 256 KiB (`max_body`) |
| Stored tasks | 1000; the oldest is dropped first (`max_tasks`) |
| Parts per message | 32 (`max_parts`) |
| `messageId`, `contextId`, `taskId`, each `extensions` / `referenceTaskIds` entry | 256 chars (`models.MAX_ID_LENGTH`) |
| `extensions` / `referenceTaskIds` entries | 32 (`models.MAX_ID_LIST`) |
| Nesting depth of a carried Beacon envelope | 64 (`mapping.MAX_ENVELOPE_DEPTH`); deeper is `-32602`, reason `invalid_envelope` |
| SSE events per streaming answer | 16 (`max_stream_events`); below 3 the intermediate events are dropped, never the final Task |

Binding to a wildcard host (`0.0.0.0`, `::`) needs a public URL (`--url`, or `url=` on
`A2AServer`); otherwise the Agent Card would advertise an unreachable `http://0.0.0.0:...`
endpoint, so `beacon a2a serve` exits with code 2 and `A2AServer.start` raises `ValueError`.

Bad input gets a JSON-RPC error: parse `-32700` (including a nesting bomb such as
`"[" * 40000` that fits under `max_body`), invalid request `-32600`, unknown method
`-32601`, invalid params `-32602`, task not found `-32001`, task not cancelable `-32002`. The
server never answers with an HTTP 500 and never returns a stack trace. Both the 1.0 method names
(`SendMessage`, `GetTask`, `CancelTask`) and the v0.3 names (`message/send`, `tasks/get`,
`tasks/cancel`) are accepted. Each gets the result shape of the version it belongs to. The server
does not require the `A2A-Version` header.

Client (`A2AClient` / `A2ATransport`):

- TLS verification is on by default (`verify_ssl=True`).
- Responses are limited to 1 MiB (`max_response_bytes`).
- A timeout is always set (default 10 s). Each request has one overall deadline of the same
  length covering the connect, the TLS handshake, the status line and headers, and the body. A
  watchdog shuts the connection down at the deadline, so a server that sends one byte at a time
  cannot hold the client past it. For the header phase this holds on sessions the client
  creates itself, over plain HTTP and HTTPS (the watchdog holds a duplicate of the TCP socket,
  because TLS wrapping detaches the original). HTTP proxies use the same connection classes,
  but that path has not been tested. A caller-supplied
  `session` and SOCKS proxies get only the per-read timeout for the header phase.
- A response that is not valid JSON, including a nesting bomb, raises `A2AError`
  (`-32006`, reason `invalid_json`), never a bare `RecursionError`.
- Streaming (`stream_message` / `stream_envelope`): one overall deadline (`timeout=`, default
  the client's `timeout`) covers the request, the headers and the whole stream. Gaps between
  events may last as long as that deadline allows; the ctor `timeout` does not cap them (the
  official SDK server pings only every 15 s). Total bytes are capped at `max_response_bytes`,
  each event or line at `max_event_bytes` (256 KiB), and the event count at
  `max_stream_events` (64). The client asks for `Accept-Encoding: identity`; a peer that
  compresses the stream anyway is decoded, and the decoded bytes count against the caps.
- **SSRF guard:** the client only follows the RPC `url` in an Agent Card when it has the same
  origin as the card's URL, unless you pass `allow_cross_origin=True`. It does not follow
  redirects to a different origin.
- It sends `A2A-Version: 1.0` (`0.3` when the peer only offers a v0.3 JSON-RPC interface; the
  official SDK's v0.3 handler refuses `1.0` there).

## Not supported (yet)

These are honest gaps, not hidden features:

- **`SubscribeToTask`** (re-attaching to a task's stream). It gets `-32004`. Streaming sends
  are supported.
- **Push notifications** (`*TaskPushNotificationConfig`). The card says `pushNotifications: false`.
- **JSON-RPC batch requests.** A JSON array body gets `-32600` (invalid request).
- `ListTasks`, `GetExtendedAgentCard`, and the gRPC and HTTP+JSON bindings. Only the JSONRPC
  binding is served.
- **Authentication schemes** (`securitySchemes`). The endpoint is open. Identity comes from
  Beacon signatures, not from A2A auth. Put it behind your own proxy if you need access control.
- **Task lifecycle.** Each message is handled synchronously and the task finishes at once, so
  there are no long-running `TASK_STATE_WORKING` tasks. A streaming answer reports
  `SUBMITTED` and `WORKING` before the final Task, but the work is already done by then.
- The task store is in memory and does not survive a restart.
- Only the receiving agent's reply envelope is signed. A2A artifacts, history and metadata are
  **not** covered by any Beacon signature.
