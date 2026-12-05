// SPDX-License-Identifier: MIT
// Drive any A2A 1.0 agent with the official @a2a-js/sdk client. Used by
// tests/test_a2a_js_interop.py against Beacon's Python A2AServer.
//
// Usage: node client.mjs <base_url> <message.json> [--get] [--cancel]
//   message.json: an A2A 1.0 Message in proto-JSON form (camelCase keys,
//                 ROLE_* enum names, parts as {"text"} / {"data", "mediaType"}),
//                 e.g. the output of beacon_skill.a2a.mapping.envelope_to_message.
//   --get:        after sending, call GetTask on the returned task id.
//   --cancel:     after sending, call CancelTask on the returned task id.
//
// Prints ONE line of JSON on stdout:
//   {"sdk_version", "transport", "protocol_version", "card",
//    "result": {"task": {...}} | {"message": {...}},
//    "get_task"?: {"ok", "task"|"error"}, "cancel"?: {"ok", "task"|"error"}}
// Every object is converted back to proto-JSON with the SDK's own toJSON.
// Exit code 0 when the send succeeded, 1 on any send/card failure (with
// {"error": {...}} on stdout), 2 on bad usage.

import { readFileSync } from 'node:fs';
import { AgentCard, Message, Task } from '@a2a-js/sdk';
import { ClientFactory } from '@a2a-js/sdk/client';

const TIMEOUT_MS = 15000;

function errorInfo(err) {
  const out = {
    name: err?.name ?? typeof err, // semantic A2A error name, e.g. TaskNotCancelableError
    class: err?.constructor?.name ?? typeof err, // e.g. JsonRpcTaskNotCancelableError
    message: String(err?.message ?? err),
  };
  // JSON-RPC errors carry the wire code as `envelopeCode` (SDK 1.x); `reason`
  // is the google.rpc.ErrorInfo reason. Exposed as `code` for the caller.
  if (err?.envelopeCode !== undefined) out.code = err.envelopeCode;
  else if (err?.code !== undefined) out.code = err.code;
  for (const k of ['reason', 'data']) {
    if (err && err[k] !== undefined) out[k] = err[k];
  }
  if (err?.errorResponse !== undefined) out.errorResponse = err.errorResponse;
  return out;
}

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}

async function main(argv) {
  const positional = argv.filter((a) => !a.startsWith('--'));
  const flags = new Set(argv.filter((a) => a.startsWith('--')));
  if (positional.length !== 2) {
    process.stderr.write('usage: node client.mjs <base_url> <message.json> [--get] [--cancel]\n');
    return 2;
  }
  const [baseUrl, messageFile] = positional;
  const sdkVersion = JSON.parse(
    readFileSync(new URL('./node_modules/@a2a-js/sdk/package.json', import.meta.url), 'utf8'),
  ).version;
  const message = Message.fromJSON(JSON.parse(readFileSync(messageFile, 'utf8')));
  const opts = () => ({ signal: AbortSignal.timeout(TIMEOUT_MS) });

  const out = { sdk_version: sdkVersion };
  let client;
  try {
    client = await new ClientFactory().createFromUrl(baseUrl);
    out.transport = client.transport.protocolName;
    out.protocol_version = client.protocolVersion;
    out.card = AgentCard.toJSON(await client.getAgentCard(opts()));
  } catch (err) {
    emit({ ...out, error: { stage: 'card', ...errorInfo(err) } });
    return 1;
  }

  let result;
  try {
    // Non-streaming SendMessage (blocking by default).
    result = await client.sendMessage({ message }, opts());
  } catch (err) {
    emit({ ...out, error: { stage: 'send', ...errorInfo(err) } });
    return 1;
  }
  // SendMessageResult = Message | Task; a Task has `status`, a Message has `role`.
  const isTask = result && typeof result === 'object' && 'status' in result;
  out.result = isTask ? { task: Task.toJSON(result) } : { message: Message.toJSON(result) };

  if (isTask) {
    if (flags.has('--get')) {
      try {
        out.get_task = { ok: true, task: Task.toJSON(await client.getTask({ id: result.id }, opts())) };
      } catch (err) {
        out.get_task = { ok: false, error: errorInfo(err) };
      }
    }
    if (flags.has('--cancel')) {
      try {
        out.cancel = { ok: true, task: Task.toJSON(await client.cancelTask({ id: result.id }, opts())) };
      } catch (err) {
        out.cancel = { ok: false, error: errorInfo(err) };
      }
    }
  }
  emit(out);
  return 0;
}

main(process.argv.slice(2)).then(
  (code) => process.exit(code),
  (err) => {
    emit({ error: { stage: 'fatal', ...errorInfo(err) } });
    process.exit(1);
  },
);
