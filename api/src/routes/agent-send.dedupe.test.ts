/**
 * A resent POST /send (the browser lost the first answer, the person pressed send again on the restored words) is
 * one message: the repeat with the same client_send_id gets the first answer and nothing reaches the agent again.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { Request, Response } from 'express';
import { handleAgentSend, type AgentSendDeps, type GatewayInjectResult, type MsgStoreSendResult } from './agent-send.js';
import { createSendDedupe } from '../lib/sendDedupe.js';

function req(body: any, headers: Record<string, string> = {}, id = 'gm'): Request {
  return { params: { id }, body, headers, query: {} } as unknown as Request;
}

function fakeRes() {
  const calls: { status?: number; json?: any; headers: Record<string, string> } = { headers: {} };
  const res = {
    status(code: number) { calls.status = code; return res; },
    json(body: any) { calls.json = body; return res; },
    setHeader(k: string, v: string) { calls.headers[k] = v; },
  } as unknown as Response;
  return { res, calls };
}

function deps(over: Partial<AgentSendDeps> = {}) {
  const sent: string[] = [];
  const d: AgentSendDeps = {
    agentExists: () => true,
    resolveSession: (id) => `session-${id}`,
    gatewayInject: async (_s, text): Promise<GatewayInjectResult> => { sent.push(text); return { httpStatus: 200, ok: true, delivered: true, attempts: 1 }; },
    msgStoreSend: async (): Promise<MsgStoreSendResult> => ({ sent: true, id: 'msg_test1' }),
    sendDedupe: createSendDedupe(),
    ...over,
  };
  return { d, sent };
}

const ID = 'c0ffee00-1111-4222-8333-444455556666';

test('a repeat of a delivered send is answered from the first, and the agent gets it once', async () => {
  const { d, sent } = deps();
  const a = fakeRes();
  await handleAgentSend(d, req({ text: 'hello', client_caps: ['send-states'], client_send_id: ID }), a.res);
  const b = fakeRes();
  await handleAgentSend(d, req({ text: 'hello', client_caps: ['send-states'], client_send_id: ID }), b.res);
  assert.equal(sent.length, 1);
  assert.equal(a.calls.status, 200);
  assert.equal(b.calls.status, 200);
  assert.equal(b.calls.json.state, a.calls.json.state);
  assert.equal(b.calls.json.replayed, true);
  assert.equal(a.calls.json.replayed, undefined);
  assert.equal(b.calls.headers['X-Orchestra-Replayed'], '1');
});

test('a repeat that arrives while the first is still running waits for it, and nothing is sent twice', async () => {
  let release!: () => void;
  const gate = new Promise<void>((r) => { release = r; });
  const { d, sent } = deps({
    gatewayInject: async (_s, text) => { sent.push(text); await gate; return { httpStatus: 200, ok: true, delivered: true, attempts: 1 }; },
  });
  const a = fakeRes(); const b = fakeRes();
  const pa = handleAgentSend(d, req({ text: 'hi', client_send_id: ID }), a.res);
  const pb = handleAgentSend(d, req({ text: 'hi', client_send_id: ID }), b.res);
  await new Promise((r) => setTimeout(r, 20));
  release();
  await Promise.all([pa, pb]);
  assert.equal(sent.length, 1);
  assert.equal(a.calls.status, 200);
  assert.equal(b.calls.status, 200);
  assert.equal(b.calls.json.replayed, true);
});

test('the same id with different words is refused with 409, and only the first words were sent', async () => {
  const { d, sent } = deps();
  await handleAgentSend(d, req({ text: 'first words', client_send_id: ID }), fakeRes().res);
  const b = fakeRes();
  await handleAgentSend(d, req({ text: 'other words', client_send_id: ID }), b.res);
  assert.equal(sent.length, 1);
  assert.equal(b.calls.status, 409);
  assert.equal(b.calls.json.reason, 'send_id_reused');
  assert.match(b.calls.json.error, /Nothing was sent\.$/);
});

test('no id, or an id of the wrong shape, sends every time as before', async () => {
  const { d, sent } = deps();
  for (const body of [{ text: 'x' }, { text: 'x' }, { text: 'x', client_send_id: 'short' }, { text: 'x', client_send_id: 'short' },
    { text: 'x', client_send_id: 'has spaces in it!' }, { text: 'x', client_send_id: 12345678 }]) {
    const r = fakeRes();
    await handleAgentSend(d, req(body), r.res);
    assert.equal(r.calls.status, 200);
    assert.equal(r.calls.json.replayed, undefined);
  }
  assert.equal(sent.length, 6);
});

test('a refused first send is not kept: the retry runs', async () => {
  let exists = false;
  const { d, sent } = deps({ agentExists: () => exists });
  const a = fakeRes();
  await handleAgentSend(d, req({ text: 'hi', client_send_id: ID }), a.res);
  assert.equal(a.calls.status, 404);
  exists = true;
  const b = fakeRes();
  await handleAgentSend(d, req({ text: 'hi', client_send_id: ID }), b.res);
  assert.equal(b.calls.status, 200);
  assert.equal(b.calls.json.replayed, undefined);
  assert.equal(sent.length, 1);
});

test('the key is per agent: the same id to two agents is two sends', async () => {
  const { d, sent } = deps();
  await handleAgentSend(d, req({ text: 'hi', client_send_id: ID }, {}, 'gm'), fakeRes().res);
  await handleAgentSend(d, req({ text: 'hi', client_send_id: ID }, {}, 'other'), fakeRes().res);
  assert.equal(sent.length, 2);
});

test('two people never share an entry (trusted proxy names them); a missing identity is refused as before', async () => {
  const prev = process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS;
  process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS = '1';
  try {
    const { d, sent } = deps();
    const h = (u: string) => ({ 'x-orchestra-user': u, 'x-orchestra-role': 'admin', 'x-orchestra-allowed-agents': '*' });
    await handleAgentSend(d, req({ text: 'hi', client_send_id: ID }, h('alice')), fakeRes().res);
    const b = fakeRes();
    await handleAgentSend(d, req({ text: 'hi', client_send_id: ID }, h('bob')), b.res);
    assert.equal(b.calls.json.replayed, undefined);
    assert.equal(sent.length, 2);
    const c = fakeRes();
    await handleAgentSend(d, req({ text: 'hi', client_send_id: ID }), c.res);
    assert.equal(c.calls.status, 401);
    assert.equal(sent.length, 2);
  } finally {
    if (prev === undefined) delete process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS; else process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS = prev;
  }
});

test('every replay and every conflict is one log line: agent, principal, key prefix, result', async () => {
  const lines: string[] = [];
  const orig = console.log;
  console.log = (...a: unknown[]) => { lines.push(a.join(' ')); };
  try {
    const { d } = deps();
    await handleAgentSend(d, req({ text: 'hi', client_send_id: ID }), fakeRes().res);
    await handleAgentSend(d, req({ text: 'hi', client_send_id: ID }), fakeRes().res);
    await handleAgentSend(d, req({ text: 'bye', client_send_id: ID }), fakeRes().res);
  } finally { console.log = orig; }
  const mine = lines.filter((l) => l.startsWith('[send-dedupe]'));
  assert.equal(mine.length, 2);
  assert.match(mine[0], /^\[send-dedupe\] agent=gm principal=\S+ key=c0ffee00 result=replayed$/);
  assert.match(mine[1], /result=conflict$/);
  assert.ok(!mine.join('\n').includes(ID), 'only the key prefix is logged');
});

test('an "unknown" (keys typed, submit unconfirmed) is replayed: a resend could deliver it twice', async () => {
  const { d, sent } = deps({
    gatewayInject: async (_s, text) => { sent.push(text); return { httpStatus: 502, ok: false, reason: 'unverified_submit' } as GatewayInjectResult; },
  });
  const a = fakeRes();
  await handleAgentSend(d, req({ text: 'hi', client_caps: ['send-states'], client_send_id: ID }), a.res);
  assert.equal(a.calls.status, 502);
  assert.equal(a.calls.json.state, 'unknown');
  const b = fakeRes();
  await handleAgentSend(d, req({ text: 'hi', client_caps: ['send-states'], client_send_id: ID }), b.res);
  assert.equal(sent.length, 1);
  assert.equal(b.calls.status, 502);
  assert.equal(b.calls.json.replayed, true);
});

test('a refusal where nothing was sent (the agent box holds a draft) is not kept: the retry sends for real', async () => {
  let draft = true;
  const { d, sent } = deps({
    gatewayInject: async (_s, text) => {
      if (draft) return { httpStatus: 409, ok: false, reason: 'composer_has_draft', composer_text: 'their own draft' } as GatewayInjectResult;
      sent.push(text); return { httpStatus: 200, ok: true, delivered: true, attempts: 1 };
    },
  });
  const a = fakeRes();
  await handleAgentSend(d, req({ text: 'hi', client_caps: ['send-states'], client_send_id: ID }), a.res);
  assert.equal(a.calls.status, 409);
  draft = false;
  const b = fakeRes();
  await handleAgentSend(d, req({ text: 'hi', client_caps: ['send-states'], client_send_id: ID }), b.res);
  assert.equal(b.calls.status, 200);
  assert.equal(b.calls.json.replayed, undefined);
  assert.equal(sent.length, 1);
});
