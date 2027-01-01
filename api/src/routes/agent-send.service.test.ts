/**
 * A send to a service seat (registry runtime "service": a proxy or daemon registered as a seat) on
 * POST /api/agents/:id/send is refused with one plain line, before the gateway: nothing is typed, and the durable
 * fallback never parks the words in a mailbox nobody reads (gm msg_99e0f9fd). Every other seat sends as before.
 *
 * Run: npx tsx --test src/routes/agent-send.service.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { Request, Response } from 'express';
import { handleAgentSend, SERVICE_SEAT_REFUSAL, type AgentSendDeps, type GatewayInjectResult } from './agent-send.js';

function req(id: string, body: any): Request {
  return { params: { id }, body, headers: {}, query: {} } as unknown as Request;
}

function fakeRes() {
  const calls: { status?: number; json?: any } = {};
  const res = {
    status(code: number) { calls.status = code; return res; },
    json(body: any) { calls.json = body; return res; },
  } as unknown as Response;
  return { res, calls };
}

function deps(seen: string[], isService?: (id: string) => boolean): AgentSendDeps {
  return {
    agentExists: () => true,
    ...(isService ? { isService } : {}),
    resolveSession: (id: string) => id,
    gatewayInject: async (session: string) => { seen.push(`inject:${session}`); return DELIVERED; },
    msgStoreSend: async () => { seen.push('stored'); return { ok: true, id: 'msg_sample' } as any; },
  };
}

const DELIVERED: GatewayInjectResult = { httpStatus: 200, ok: true, delivered: true, attempts: 1 };
const SERVICES = new Set(['demo-svc']);

test('a service seat is refused with the plain line; nothing reaches the gateway or the mail store', async () => {
  for (const caps of [['send-states'], undefined]) {
    const seen: string[] = [];
    const { res, calls } = fakeRes();
    await handleAgentSend(deps(seen, (id) => SERVICES.has(id)), req('demo-svc', { text: 'hello', client_caps: caps }), res);
    assert.equal(calls.status, 403);
    assert.deepEqual(calls.json, { ok: false, delivered: false, reason: 'service_seat', error: SERVICE_SEAT_REFUSAL, agent: 'demo-svc' });
    assert.deepEqual(seen, []);
  }
  assert.equal(SERVICE_SEAT_REFUSAL, "This is a service, not an agent: it can't read messages.");
});

test('an agent seat sends as before', async () => {
  const seen: string[] = [];
  const { res, calls } = fakeRes();
  await handleAgentSend(deps(seen, (id) => SERVICES.has(id)), req('dev-demo', { text: 'hello', client_caps: ['send-states'] }), res);
  assert.equal(calls.status, 200);
  assert.deepEqual(seen, ['inject:dev-demo']);
});

test('deps without isService treat no seat as a service (older callers unchanged)', async () => {
  const seen: string[] = [];
  const { res, calls } = fakeRes();
  await handleAgentSend(deps(seen), req('demo-svc', { text: 'hello', client_caps: ['send-states'] }), res);
  assert.equal(calls.status, 200);
  assert.deepEqual(seen, ['inject:demo-svc']);
});

test("the gateway's own service_seat refusal is answered as the refusal, never parked as mail", async () => {
  const seen: string[] = [];
  const d: AgentSendDeps = {
    ...deps(seen, () => false),
    gatewayInject: async (session: string) => {
      seen.push(`inject:${session}`);
      return { httpStatus: 409, ok: false, delivered: false, reason: 'service_seat', activity: SERVICE_SEAT_REFUSAL } as any;
    },
  };
  const { res, calls } = fakeRes();
  await handleAgentSend(d, req('demo-svc', { text: 'hello', client_caps: ['send-states'] }), res);
  assert.equal(calls.status, 403);
  assert.equal(calls.json.reason, 'service_seat');
  assert.deepEqual(seen, ['inject:demo-svc']);          // never 'stored'
});
