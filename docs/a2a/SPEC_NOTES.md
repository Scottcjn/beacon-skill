# A2A wire-level facts (SPEC_NOTES)

Research for `feat/a2a-interop-loop`, 2026-12-05. **Where this file and DESIGN.md
disagree on wire details, this file wins.**

Sources (abbreviations used below):
- **[SPEC]** https://a2a-protocol.org/latest/specification/ (Latest Released Version `1.0.0`)
- **[SPEC025]** https://a2a-protocol.org/v0.2.5/specification/ (deprecated)
- **[SDK]** `a2a-sdk==1.4.0` installed in `.venv` (`pip install 'a2a-sdk[http-server]'`), proto package
  `lf.a2a.v1`, protobuf runtime 7.36.2. Paths are relative to `site-packages/a2a/`.
- **[RAN]** = verified by running a probe script (since deleted): the SDK client talking to a stdlib stub server, with requests captured.

## 1. Version

| Fact | Value | Source |
|---|---|---|
| Current protocol version string | `"1.0"` (Major.Minor; patch "SHOULD NOT be used in requests, responses and Agent Cards") | [SPEC] §3.6; [SDK] `utils/constants.py` `PROTOCOL_VERSION_CURRENT = '1.0'` |
| Legacy version | `"0.3"` | [SDK] `utils/constants.py` `PROTOCOL_VERSION_0_3` |
| → `A2A_PROTOCOL_VERSION = "1.0"` | | |

## 2. JSON-RPC methods (binding: JSON-RPC 2.0 over HTTP(S), `Content-Type: application/json`)

| Purpose | Current (1.0) | Legacy v0.3 alias |
|---|---|---|
| send | `SendMessage` | `message/send` |
| stream | `SendStreamingMessage` | `message/stream` |
| get task | `GetTask` | `tasks/get` |
| cancel | `CancelTask` | `tasks/cancel` |
| list | `ListTasks` | (none) |
| resubscribe | `SubscribeToTask` | `tasks/resubscribe` |
| extended card | `GetExtendedAgentCard` | `agent/getAuthenticatedExtendedCard` |
| push cfg | `CreateTaskPushNotificationConfig`, `GetTaskPushNotificationConfig`, `ListTaskPushNotificationConfigs`, `DeleteTaskPushNotificationConfig` | `tasks/pushNotificationConfig/{set,get,list,delete}` |

Sources: [SPEC] §9.4; [SDK] `server/routes/jsonrpc_dispatcher.py` (method table, lines ~115-125),
`client/transports/jsonrpc.py` (`method='SendMessage'`, `'GetTask'`, ...); legacy names in
`compat/v0_3/types.py` (`method: Literal['message/send']`, `'tasks/get'`, `'tasks/cancel'`, ...).
→ `METHOD_SEND="SendMessage"`, `METHOD_GET_TASK="GetTask"`, `METHOD_CANCEL_TASK="CancelTask"`,
`LEGACY_METHOD_ALIASES={"message/send":"SendMessage","tasks/get":"GetTask","tasks/cancel":"CancelTask"}`.

**Params** (proto JSON, camelCase) [SDK] `types/a2a_pb2` descriptors, REQUIRED from `google.api.field_behavior`:
- `SendMessage` params = `SendMessageRequest`: `{"message": Message (REQUIRED), "configuration"?, "metadata"?, "tenant"?}`.
  The SDK client always sends `"configuration": {}` [RAN]. The server must tolerate it.
- `GetTask` params = `{"id": str (REQUIRED), "historyLength"?: int, "tenant"?}`
- `CancelTask` params = `{"id": str (REQUIRED), "metadata"?, "tenant"?}`
- v0.3 used `{"id": ...}` for tasks/get and tasks/cancel as well (`compat/v0_3/types.py` TaskQueryParams/TaskIdParams).
- The SDK client uses a string uuid4 as the JSON-RPC `id` [RAN].

**Result shapes (important):**
- `SendMessage` result is **wrapped**: `{"task": {...}}` OR `{"message": {...}}` (oneof `payload` of
  `SendMessageResponse`). [SPEC] §9.4.1; [SDK] `SendMessageResponse` fields `task`, `message`.
  [RAN] If a server returns a bare Task to `SendMessage`, the SDK parses it as an **empty**
  response (`WhichOneof('payload') is None`). It does not raise, and the result is silently lost.
- `GetTask` / `CancelTask` result is the bare `Task` object [SDK] `client/transports/jsonrpc.py` (`parse_lenient(result, Task())`).
- Legacy `message/send` result: the bare `Task` or `Message` carrying `"kind": "task"|"message"` (`compat/v0_3/types.py`
  SendMessageSuccessResponse). → The server should answer in the shape of whichever method name was called.

## 3. Objects (proto JSON = camelCase keys; enums serialized as SCREAMING_SNAKE names)

REQUIRED lists come from proto `field_behavior` in [SDK] `types/a2a_pb2`. [SPEC] §4.1.

- **Message**: REQUIRED `messageId`, `role`, `parts`. Optional: `contextId`, `taskId`, `metadata` (object),
  `extensions` (list of URI strings), `referenceTaskIds` (list of strings).
- **Part**: exactly one of `text` (str) | `raw` (base64 bytes) | `url` (str) | `data` (any JSON value, proto
  `google.protobuf.Value`). Optional: `metadata`, `filename`, `mediaType` (allowed on every part type).
  [SPEC] §4.1.6: "A `Part` MUST contain exactly one of the following: `text`, `raw`, `url`, `data`".
  **Discrimination in 1.0 = which member is present. No `kind`.** [SPEC] App. A.2.1: "The `kind` field is
  no longer part of the protocol and should not be emitted."
  - v0.3 shape (accept on input only): `{"kind":"text","text":..}`, `{"kind":"data","data":{..}}`,
    `{"kind":"file","file":{"bytes"|"uri", "mimeType"?, "name"?}}`, with `metadata` optional (`compat/v0_3/types.py`).
  - Wire example [RAN]: `{"data": {"beacon_envelope": {...}}, "mediaType": "application/vnd.beacon.envelope+json"}`
- **Task**: REQUIRED `id`, `status`. Optional: `contextId`, `artifacts` (list), `history` (list of Message), `metadata`.
  (The v0.3 Task also had `"kind":"task"` and required `contextId`. Do not emit `kind` in 1.0.)
- **TaskStatus**: REQUIRED `state`. Optional: `message` (Message), `timestamp` (RFC3339 string, proto Timestamp).
- **Artifact**: REQUIRED `artifactId`, `parts`. Optional: `name`, `description`, `metadata`, `extensions`.

### Task states (exact strings) [SPEC] §4.1.3; [SDK] `TaskState` enum, `utils/constants.py`
`TASK_STATE_SUBMITTED`, `TASK_STATE_WORKING`, `TASK_STATE_COMPLETED`, `TASK_STATE_FAILED`,
`TASK_STATE_CANCELED`, `TASK_STATE_INPUT_REQUIRED`, `TASK_STATE_REJECTED`, `TASK_STATE_AUTH_REQUIRED`
(plus `TASK_STATE_UNSPECIFIED`, never emit it).
- **Terminal**: `TASK_STATE_COMPLETED`, `TASK_STATE_FAILED`, `TASK_STATE_CANCELED`, `TASK_STATE_REJECTED`
  (`TERMINAL_TASK_STATES`). Interrupted (not terminal): `TASK_STATE_INPUT_REQUIRED`, `TASK_STATE_AUTH_REQUIRED`.
- v0.3 strings: `submitted`, `working`, `input-required`, `completed`, `canceled`, `failed`, `rejected`,
  `auth-required`, `unknown` (`compat/v0_3/types.py` TaskState).
- [RAN] **The SDK silently maps unknown or lowercase state strings to `0` (UNSPECIFIED)** under
  `ignore_unknown_fields` (`parse_lenient({'status':{'state':'completed'}})` → state 0). Always emit the
  SCREAMING form on 1.0 methods.

### Roles
`ROLE_USER`, `ROLE_AGENT` (`ROLE_UNSPECIFIED` is never emitted). v0.3: `user`, `agent`. [SPEC] §4.1.5; [SDK] `Role` enum; [RAN].
→ `ROLE_USER="ROLE_USER"`, `ROLE_AGENT="ROLE_AGENT"`. Accept the lowercase forms on input from v0.3 peers.

## 4. Agent Card

- **Well-known path (current)**: `/.well-known/agent-card.json`. [SPEC] §8.2; [SDK] `utils/constants.py`
  `AGENT_CARD_WELL_KNOWN_PATH`; [RAN] the SDK client GETs exactly this path.
- **Legacy path**: `/.well-known/agent.json` ([SPEC025] §5.3, v0.2.x). The SDK does not probe it.
  → `LEGACY_AGENT_CARD_PATHS = ("/.well-known/agent.json",)`.
- **REQUIRED** ([SDK] proto field_behavior; matches [SPEC] §4.4.1): `name`, `description`,
  `supportedInterfaces`, `version`, `capabilities`, `defaultInputModes`, `defaultOutputModes`, `skills`.
  Optional: `provider {url, organization}`, `documentationUrl`, `securitySchemes`, `securityRequirements`,
  `signatures`, `iconUrl`.
- **RPC endpoint / transport declaration**: there is no top-level `url` in 1.0. Use
  `supportedInterfaces: [AgentInterface]`. **AgentInterface** REQUIRED: `url`, `protocolBinding`
  (`"JSONRPC"` | `"HTTP+JSON"` | `"GRPC"`), `protocolVersion` (`"1.0"`). Optional: `tenant`.
  [SPEC] §4.4.6; [SDK] `TransportProtocol` in `utils/constants.py`.
  ```json
  "supportedInterfaces": [{"url": "https://host/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}]
  ```
  - [SDK] `client/client_factory.py::_find_best_interface` prefers `protocolVersion` 1.0. A value in
    `0.3 <= v < 1.0` selects the **v0.3 compat transport** (old method names and shapes). The client POSTs to
    `interface.url` as-is.
  - [SDK] `client/card_resolver.py::parse_agent_card` maps a v0.3 card (top-level `url`, `preferredTransport`
    default `"JSONRPC"`, `protocolVersion` default `"0.3.0"`, `additionalInterfaces[{url,transport}]`) onto
    `supportedInterfaces`, but only when `supportedInterfaces` is absent. Otherwise the top-level `url` is dropped.
    → For maximum compatibility, emit `supportedInterfaces` (authoritative) **and** the legacy top-level
    `url` + `preferredTransport: "JSONRPC"` + `protocolVersion: "1.0"` (1.0 parsers ignore these).
- **capabilities** (all optional): `streaming` (bool), `pushNotifications` (bool), `extendedAgentCard` (bool;
  in v0.3 this was the top-level `supportsAuthenticatedExtendedCard`), `extensions: [AgentExtension]`.
- **AgentExtension**: `uri` (str), `description` (str), `required` (bool), `params` (JSON object). All are
  optional in the proto, but always set `uri`. [SPEC] §4.4.4; [RAN] round-tripped `{"uri":"urn:x","required":false,"params":{"a":1}}`.
- **AgentSkill** REQUIRED: `id`, `name`, `description`, `tags` (list of str). Optional: `examples`, `inputModes`,
  `outputModes`, `securityRequirements`.
- Card JSON example ([SPEC] §8.4.1, abridged):
  ```json
  {"name":"Example Agent","description":"...","version":"1.0.0",
   "supportedInterfaces":[{"url":"https://example.com/a2a/v1","protocolBinding":"JSONRPC","protocolVersion":"1.0"}],
   "capabilities":{"streaming":false,"pushNotifications":false},
   "defaultInputModes":["text/plain"],"defaultOutputModes":["text/plain"],
   "skills":[{"id":"echo","name":"Echo","description":"Echoes the input.","tags":["echo"]}]}
  ```

## 5. Errors (JSON-RPC `error.code`) [SPEC] §9.5; [SDK] `utils/errors.py` `JSON_RPC_ERROR_CODE_MAP`

| code | name | → models.py |
|---|---|---|
| -32700 | JSONParseError | ERR_PARSE |
| -32600 | InvalidRequestError | ERR_INVALID_REQUEST |
| -32601 | MethodNotFoundError | ERR_METHOD_NOT_FOUND |
| -32602 | InvalidParamsError | ERR_INVALID_PARAMS |
| -32603 | InternalError | ERR_INTERNAL |
| **-32001** | TaskNotFoundError | ERR_TASK_NOT_FOUND |
| **-32002** | TaskNotCancelableError | ERR_TASK_NOT_CANCELABLE |
| -32003 | PushNotificationNotSupportedError | (optional) |
| **-32004** | UnsupportedOperationError | ERR_UNSUPPORTED_OPERATION |
| **-32005** | ContentTypeNotSupportedError | ERR_CONTENT_TYPE_NOT_SUPPORTED |
| -32006 | InvalidAgentResponseError | (optional) |
| -32007 | ExtendedAgentCardNotConfiguredError | (optional) |
| -32008 | ExtensionSupportRequiredError | (optional) |
| -32009 | VersionNotSupportedError | (optional, `ERR_VERSION_NOT_SUPPORTED`) |

The SDK client maps these codes back to typed errors even on a non-2xx HTTP status
(`client/transports/jsonrpc.py::_handle_http_error`). Returning HTTP 200 with a JSON-RPC error body is fine.

## 6. HTTP headers

- `A2A-Version`: [SPEC] "Clients MUST send the `A2A-Version` header with each request"; "Agents MUST interpret
  empty value as 0.3 version". [SDK] `utils/version_validator.py` treats **missing or empty** as `"0.3"`, and
  compares major only (`1.x` is OK for an expected `1.0`). [RAN] the SDK client sends `A2A-Version: 1.0` on the card GET and on the RPC POST.
  The query parameter `?A2A-Version=1.0` is also allowed ([SPEC]).
  → Recommendation for the Beacon server: **be lenient**. Accept a missing header, `0.3`, and `1.x`. Answer by
  method name (current vs legacy). Optionally return -32009 only for a major version != 1 or 0.
  The Beacon client should send `A2A-Version: 1.0`.
- `A2A-Extensions`: comma-separated extension URIs the client activates ([SPEC]; [SDK] `extensions/common.py`
  `HTTP_EXTENSION_HEADER`). v0.3 used `X-A2A-Extensions` (`compat/v0_3/extension_headers.py`).
  → The Beacon client should send `A2A-Extensions: <BEACON_EXTENSION_URI>` when it carries an envelope. The server must not require it.
- `Content-Type: application/json` for requests and responses ([SPEC] §9.1; [RAN]). SSE (`text/event-stream`) is for streaming only.
- Push-notification token header: `X-A2A-Notification-Token` ([SDK] `server/tasks/base_push_notification_sender.py`) is out of scope.

## 7. ⚠️ Interop hazard: `data` parts go through `google.protobuf.Value`, so numbers become floats

[RAN]: through the SDK, `data` part `{"ts":1733420000,"big":2**60,"l":[1]}` becomes
`{"ts":1733420000.0,"big":1.152921504606847e+18,"l":[1.0]}`. **Every integer becomes a float** (JSON number = double).
Integers above 2^53 lose precision.
Beacon's `codec._canonical_json` (`json.dumps(sort_keys=True)`) would then serialize `1733420000.0`, which is **not** the
signed bytes. Result: any Beacon envelope that went through the official SDK (the loop's `sdk_client` check, or any
SDK-based peer that re-serializes) **fails `verify_envelope`**, even though it was not tampered with.
Recommendation for mapping.py (core owner):
1. Before `codec.verify_envelope`, normalize the extracted envelope recursively: `float` with `.is_integer()` and
   `abs(x) <= 2**53` → `int`. This is a canonicalization, not a downgrade. A real tamper still fails.
   Beacon envelopes do not carry integral floats legitimately (`ts` is int: `guard._to_int`).
2. Additionally (optional), put the verbatim envelope JSON *string* in the data part
   (`{"beacon_envelope_json": "<exact json>"}`) or in `metadata`, and prefer it when present. Strings survive protobuf unchanged.
Our own Flask server and `requests` client (no protobuf) keep ints intact. The hazard applies only to SDK hops.

## 8. Official Python client (a2a-sdk 1.4.0) to an arbitrary URL [RAN]

```python
import asyncio
from a2a.client import ClientConfig, create_client          # client/__init__.py
from a2a.types import Message, Part, Role, SendMessageRequest
from google.protobuf import json_format

async def main(base_url: str):
    # resolves {base_url}/.well-known/agent-card.json, then picks the JSONRPC interface
    client = await create_client(base_url, ClientConfig(streaming=False))
    msg = Message(message_id="m1", role=Role.ROLE_USER, parts=[Part(text="hi")])
    async for ev in client.send_message(SendMessageRequest(message=msg)):  # yields StreamResponse
        print(json_format.MessageToDict(ev))   # {"task": {...}} or {"message": {...}}
    await client.close()
asyncio.run(main("http://127.0.0.1:PORT"))
```
- Data part: `p = Part(media_type=...); p.data.CopyFrom(json_format.ParseDict(obj, struct_pb2.Value()))`
  ([RAN]; `helpers/proto_helpers.py` also has helpers).
- `client.send_message` is an **async iterator** even when not streaming. With `streaming=False` (or the card's
  `capabilities.streaming` false) it yields one `StreamResponse` with `task` or `message` set (`client/base_client.py`).
- Other calls: `await client.get_task(GetTaskRequest(id=...))`, `await client.cancel_task(CancelTaskRequest(id=...))`.
- Without card resolution: `ClientFactory(ClientConfig(...)).create(card_proto)`. `minimal_agent_card(url, ["JSONRPC"])`
  exists, but its docstring says it is "not viable itself" (bootstrap only).
- Deps pulled in: httpx, protobuf, pydantic, google-api-core, json-rpc, starlette, sse-starlette (all optional for Beacon).

## 8a. Streaming (`SendStreamingMessage`, SSE) [SDK] + [RAN], 2026-12-05 (round 2)

The spec site was unreachable from the build box during round 2 (ETIMEDOUT), so everything here
comes from a2a-sdk 1.4.0 source and from running it, not from spec text.

- **Request:** `method: "SendStreamingMessage"`, params = `MessageToDict(SendMessageRequest)` (same as
  `SendMessage`), POSTed to the interface url (`client/transports/jsonrpc.py::send_message_streaming`).
  The SDK client streams only if `ClientConfig(streaming=True)` **and** `card.capabilities.streaming`
  is true (`client/base_client.py`); otherwise it does a non-streaming `SendMessage`.
- **Response framing:** `text/event-stream`. Each SSE `data:` field is a complete JSON-RPC response
  `{"jsonrpc","id","result": StreamResponse}`. `StreamResponse` is a 1.0 oneof with exactly one of
  `task` | `message` | `statusUpdate` | `artifactUpdate` (`proto_utils.to_stream_response`, camelCase).
- **TaskStatusUpdateEvent (1.0):** `taskId`, `contextId`, `status`, `metadata`. There is **no `final`**
  field (v0.3 required `final`). **TaskArtifactUpdateEvent:** `taskId`, `contextId`, `artifact`,
  `append`, `lastChunk`, `metadata`.
- **Mid-stream errors:** `event: error` with data = a JSON-RPC error response
  (`server/routes/jsonrpc_dispatcher.py`); the SDK client raises the typed error (`_handle_sse_error`).
- **Errors before the stream:** the SDK server pulls the first event eagerly, so validation errors come
  back as a plain JSON body ([RAN]: HTTP 200, `application/json`, -32602). The SDK client reads any
  non-`text/event-stream` response as one JSON-RPC response (`http_helpers.send_http_stream_request`).
- **sse_starlette framing:** CRLF line ends (`data: {...}\r\n\r\n`), `Cache-Control: no-store`,
  `X-Accel-Buffering: no`, `:` ping comments every **15 s** by default. The SDK client parser joins
  `data` lines with LF, ignores comments, and yields only on a blank line.
- **Ordering:** the SDK server source says a stream "must start with" a Task or Message. [RAN] against
  an SDK Beacon-aware agent with the card's streaming flag set: `task(TASK_STATE_SUBMITTED)`, then
  `statusUpdate(TASK_STATE_COMPLETED)` carrying the signed reply in `status.message`.
- **Termination:** the SDK base client stops after a `message` event; for task streams it reads until
  the connection closes.
- **v0.3 `message/stream`** (`compat/v0_3/types.py`): the result is a bare `Task` | `Message` |
  `TaskStatusUpdateEvent` (`kind: "status-update"`, `final: bool` required) | `TaskArtifactUpdateEvent`
  (`kind: "artifact-update"`).
- **Beacon's choices** (server.py / client.py): the server sends task(SUBMITTED), statusUpdate(WORKING),
  final task (= the `SendMessage` result), then closes; v0.3 callers get `kind` task / status-update
  (`final: false`, `working`) / task. The client converts v0.3 events to 1.0 and folds updates into
  the last Task before binding the reply.

## 8b. Other SDKs

- **`@a2a-js/sdk` 1.3.0** (npm `latest` on 2026-12-05; Node >= 20; deps `jose`, peer `express`
  ^4.21.2 || ^5.1.0) implements spec 1.0.0. [RAN] (`tests/test_a2a_js_interop.py`): its client picks
  `transport: "JSONRPC"`, `protocol_version: "1.0"` from `supportedInterfaces` and fetches
  `/.well-known/agent-card.json`. Unlike the Python SDK it keeps integers in `data` parts as integers,
  so `ts` crosses unchanged.
- Its server's `jsonRpcHandler` treats a **missing** `A2A-Version` header as 0.3 (Beacon's client always
  sends one). `cancelTask` on an already-canceled task returns the task; the Python SDK returns -32002.
- Not captured on the wire: the exact `A2A-Version` / `A2A-Extensions` headers the JS client sends.

## 9. Not confirmed / open

- Spec §9.4 does not show the JSON-RPC name of the push-config *create* method. The SDK uses `CreateTaskPushNotificationConfig`. It is out of scope.
- [SPEC] says only that an "empty" `A2A-Version` means 0.3. Treating a *missing* header as 0.3 comes from the SDK, not from spec text.
- I did not read spec Appendix A's full legacy method table. The legacy names above come from `compat/v0_3/types.py`.
- `/.well-known/agent.json` as a legacy path is from v0.2.5. I did not confirm whether v0.3.0 also served it.
- SDK *server* vs Beacon client: **tested** (2026-12-05) with a2a-sdk 1.4.0, starlette 1.10.0, uvicorn 0.55.0.
  `beacon_skill/a2a/sdk_peer.py` serves `DefaultRequestHandler` (= `DefaultRequestHandlerV2`) +
  `InMemoryTaskStore` + `create_agent_card_routes` + `create_jsonrpc_routes` (plus `create_rest_routes`
  under `/rest` for the plain agent) on Starlette/uvicorn. What ran ([RAN], `tests/test_a2a_sdk_server_interop.py`,
  loop checks `sdk_server_plain` / `sdk_server_beacon`): card fetch and JSON-RPC interface pick; `SendMessage`
  answered as `{"task": ...}`; `GetTask`; `CancelTask` on an input-required task (→ `TASK_STATE_CANCELED`),
  on a terminal task (→ -32002) and `GetTask` on an unknown id (→ -32001); a Beacon-aware executor that
  verifies the inbound envelope after the protobuf hop and returns a signed reply that verifies at the
  Beacon client after the hop back (the reply's `ts` is a float on the wire; confirmed in a test); tampered
  and replayed envelopes rejected with `TASK_STATE_REJECTED`. No change to the reply-binding or float
  normalization rules was needed.
- SDK findings from that run: an executor raising `InvalidParamsError` does reach the client as -32602, but
  the SDK logs it as a consumer failure with tracebacks, so `sdk_peer` rejects with a `TASK_STATE_REJECTED`
  task instead. With `enable_v0_3_compat=True`, legacy method names are routed to the v0.3 adapter, which
  **requires `A2A-Version` major 0** (missing header = 0.3): a client that announces `1.0` while calling
  `message/send` gets "A2A version '1.0' is not supported by this handler" (-32603). The Beacon client sent
  `1.0` there until this run; it now sends `0.3` (and `X-A2A-Extensions`) to v0.3 interfaces.
- v0.3 peers: tested only against a stub written from `compat/v0_3/types.py` shapes (`tests/test_a2a_client_v03.py`)
  and the SDK's own v0.3 compat mode, not against an independent v0.3 implementation.
- v0.3 card required fields (used by `validate_a2a_card` for cards without `supportedInterfaces`) come from
  the SDK's `compat/v0_3/types.py` `AgentCard`: `name`, `description`, `url`, `version`, `capabilities`,
  `defaultInputModes`, `defaultOutputModes`, `skills`. Cross-checked against that pydantic model and
  `parse_agent_card` in `tests/test_a2a_v03_gaps.py`.
- v0.3 streaming: tested only against a stub built from `compat/v0_3` shapes, not the SDK's
  `enable_v0_3_compat` streaming path.
