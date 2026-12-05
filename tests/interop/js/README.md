# Beacon ↔ `@a2a-js/sdk` interop harness

Two small Node scripts that let `tests/test_a2a_js_interop.py` test Beacon's A2A
code against the official **JavaScript** A2A SDK, in both directions.

- SDK: `@a2a-js/sdk` **1.3.0** (pinned in `package.json` and `package-lock.json`), which
  implements A2A protocol **1.0**. Its client reports protocol version `1.0` (sent as the
  `A2A-Version` header, per the SDK docs), uses the
  JSON-RPC binding, and reads `supportedInterfaces` from the card.
- `express` 5.1.0 (a peer dependency of the SDK's Express server adapter).
- Node.js >= 20.

## Setup

```bash
cd tests/interop/js
npm ci
```

`node_modules/` is git-ignored. If `node` is missing, or `npm ci` has not been run,
the pytest module skips with that reason; it does not fail.

## Run

```bash
.venv/bin/python -m pytest -q tests/test_a2a_js_interop.py   # from the repo root
```

## What each script does

| Script | Role |
|---|---|
| `client.mjs <base_url> <message.json> [--get] [--cancel]` | Official JS SDK **client**. Resolves the card (`ClientFactory.createFromUrl`), sends the A2A 1.0 message from the file (proto-JSON, e.g. `beacon_skill.a2a.mapping.envelope_to_message(...)`), optionally calls `GetTask` / `CancelTask` on the returned task, and prints one JSON line: `sdk_version`, `transport`, `protocol_version`, `card`, `result` (`{"task"}` or `{"message"}`), `get_task`, `cancel`. Errors carry `name`, `class`, `code` (JSON-RPC), `message`, `data`. |
| `server.mjs` | Official JS SDK **server** (`DefaultRequestHandler` + `InMemoryTaskStore` + Express `jsonRpcHandler` / `agentCardHandler`) on `127.0.0.1:<random port>`. Prints one JSON line (`ready`, `url`, `rpc_url`, `port`, `sdk_version`) and exits on SIGTERM or when stdin closes. It is a plain **echo** agent: a completed task whose status message is `"echo: <text>"` plus the caller's parts. A message whose text is exactly `beacon-js-peer:hold` leaves the task in `TASK_STATE_INPUT_REQUIRED`, so `CancelTask` can be tested. |

## What the tests prove

1. **JS client → Beacon `A2AServer`:** the JS SDK parses Beacon's card (and the Beacon
   identity in it still verifies after the JS round trip); a signed Beacon envelope is
   verified by the server and written to the inbox; the server's signed reply verifies
   with `codec.verify_envelope` and passes the Beacon client's reply-binding rules; a plain
   text message is recorded as `verified: false`; a tampered envelope gets JSON-RPC
   `-32602`; `GetTask` works and `CancelTask` on a completed task gets `-32002`.
2. **Beacon `A2AClient` → JS server:** card fetch and JSON-RPC interface pick,
   `send_envelope`, `GetTask`, `CancelTask` (input-required task cancels; terminal task
   gets `-32002`; unknown task gets `-32001`). `reply_verified` is **false**, because the
   JS agent cannot sign; it only echoes the caller's own envelope (`reply_is_request_echo`).

Unlike the Python SDK, the JS SDK keeps `data` part numbers as JSON numbers, so integers
such as `ts` come back as integers and the signature checks pass without the float fix-up.

## Out of scope

There is no JavaScript port of Beacon's Ed25519 envelope signing, so there is no
Beacon-aware JS agent here. Streaming, push notifications, the HTTP+JSON and gRPC
bindings, and the SDK's v0.3 compat mode are not tested from JS.
