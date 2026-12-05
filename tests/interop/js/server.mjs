// SPDX-License-Identifier: MIT
// A plain echo A2A agent built on the official @a2a-js/sdk server stack
// (DefaultRequestHandler + InMemoryTaskStore + Express jsonRpcHandler /
// agentCardHandler). It has no Beacon awareness: it cannot verify or sign a
// Beacon envelope. Driven by tests/test_a2a_js_interop.py.
//
// Usage: node server.mjs
// Listens on 127.0.0.1 with a random port, then prints ONE line of JSON on
// stdout: {"ready": true, "url": "...", "rpc_url": "...", "port": N, "sdk_version": "..."}.
// Exits on SIGTERM / SIGINT or when stdin closes (so a dead parent never leaves it running).
//
// Behaviour (mirrors beacon_skill/a2a/sdk_peer.py "plain" mode):
// - every message -> a completed Task whose status message (role agent) is
//   [text "echo: <first text part>"] + the caller's parts copied verbatim. A
//   signed Beacon envelope in a data part therefore comes back as the caller's
//   OWN envelope; a Beacon client must not count that as a verified reply.
// - a message whose first text part is exactly HOLD_TEXT -> a Task left in
//   TASK_STATE_INPUT_REQUIRED (not terminal), so CancelTask can be exercised.

import { readFileSync } from 'node:fs';
import { randomUUID } from 'node:crypto';
import express from 'express';
import { AgentCard, Task } from '@a2a-js/sdk';
import {
  AgentEvent,
  DefaultRequestHandler,
  InMemoryTaskStore,
} from '@a2a-js/sdk/server';
import { UserBuilder, agentCardHandler, jsonRpcHandler } from '@a2a-js/sdk/server/express';

export const HOLD_TEXT = 'beacon-js-peer:hold';
const RPC_PATH = '/a2a';
const CARD_PATH = '/.well-known/agent-card.json';

const sdkVersion = JSON.parse(
  readFileSync(new URL('./node_modules/@a2a-js/sdk/package.json', import.meta.url), 'utf8'),
).version;

function firstText(message) {
  for (const p of message?.parts ?? []) {
    if (p?.content?.$case === 'text') return p.content.value;
  }
  return '';
}

function agentMessage(task, parts) {
  return {
    messageId: randomUUID(),
    contextId: task.contextId,
    taskId: task.id,
    role: 2, // ROLE_AGENT
    parts,
    metadata: undefined,
    extensions: [],
    referenceTaskIds: [],
  };
}

function textPart(text) {
  return { content: { $case: 'text', value: text }, metadata: undefined, filename: '', mediaType: '' };
}

class PlainEchoExecutor {
  async execute(ctx, bus) {
    const user = ctx.userMessage;
    const text = firstText(user);
    const base = {
      id: ctx.taskId,
      contextId: ctx.contextId,
      artifacts: [],
      history: [user],
      metadata: undefined,
    };
    let status;
    if (text === HOLD_TEXT) {
      status = {
        state: 6, // TASK_STATE_INPUT_REQUIRED
        message: agentMessage(base, [textPart('waiting for input')]),
        timestamp: new Date().toISOString(),
      };
    } else {
      // structuredClone keeps data-part JSON (including integers) exactly as received.
      const echoed = (user.parts ?? []).map((p) => structuredClone(p));
      status = {
        state: 3, // TASK_STATE_COMPLETED
        message: agentMessage(base, [textPart('echo: ' + text), ...echoed]),
        timestamp: new Date().toISOString(),
      };
    }
    bus.publish(AgentEvent.task({ ...base, status }));
    bus.finished();
  }

  async cancelTask(taskId, bus) {
    // Not reached for our synchronous tasks (the handler cancels stored
    // non-terminal tasks itself when no executor is running), kept for the contract.
    bus.publish(AgentEvent.statusUpdate({
      taskId,
      contextId: '',
      status: { state: 5, message: undefined, timestamp: new Date().toISOString() },
      metadata: undefined,
    }));
    bus.finished();
  }
}

const app = express();
const server = app.listen(0, '127.0.0.1', () => {
  const { port } = server.address();
  const url = `http://127.0.0.1:${port}`;
  const card = AgentCard.fromJSON({
    name: 'a2a-js plain echo',
    description: 'Plain echo agent served by the official @a2a-js/sdk (no Beacon awareness).',
    version: '1.0.0',
    supportedInterfaces: [
      { url: url + RPC_PATH, protocolBinding: 'JSONRPC', protocolVersion: '1.0' },
    ],
    capabilities: { streaming: false, pushNotifications: false },
    defaultInputModes: ['text/plain', 'application/json'],
    defaultOutputModes: ['text/plain', 'application/json'],
    skills: [{ id: 'echo', name: 'Echo', description: 'Echoes the input parts.', tags: ['echo'] }],
  });
  const handler = new DefaultRequestHandler(card, new InMemoryTaskStore(), new PlainEchoExecutor());
  app.use(CARD_PATH, agentCardHandler({ agentCardProvider: handler }));
  app.use(RPC_PATH, jsonRpcHandler({ requestHandler: handler, userBuilder: UserBuilder.noAuthentication }));
  process.stdout.write(JSON.stringify({
    ready: true, url, rpc_url: url + RPC_PATH, port, sdk_version: sdkVersion,
  }) + '\n');
});

function shutdown() {
  server.close();
  server.closeAllConnections?.();
  setTimeout(() => process.exit(0), 200).unref();
}
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
process.stdin.on('end', shutdown);
process.stdin.resume();
