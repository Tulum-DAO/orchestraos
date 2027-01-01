/**
 * A send to a service seat on POST /api/agents/:id/send: the gateway decides (is_wordless_service) and answers
 * reason service_seat; the API answers that refusal with one plain line and never parks the words in a mailbox
 * nobody reads (gm msg_99e0f9fd). Every other answer is handled as before.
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

function deps(seen: string[], answer: GatewayInjectResult): AgentSendDeps {
  return {
    agentExists: () => true,
    resolveSession: (id: string) => id,
    gatewayInject: async (session: string) => { seen.push(`inject:${session}`); return answer; },
    msgStoreSend: async () => { seen.push('stored'); return { ok: true, id: 'msg_sample' } as any; },
  };
}

const REFUSED = { httpStatus: 409, ok: false, delivered: false, reason: 'service_seat',
                  detail: SERVICE_SEAT_REFUSAL, activity: SERVICE_SEAT_REFUSAL } as any as GatewayInjectResult;

test("the gateway's service_seat refusal is answered as the refusal, for both response shapes; never stored", async () => {
  for (const caps of [['send-states'], undefined]) {
    const seen: string[] = [];
    const { res, calls } = fakeRes();
    await handleAgentSend(deps(seen, REFUSED), req('demo-svc', { text: 'hello', client_caps: caps }), res);
    assert.equal(calls.status, 403);
    assert.deepEqual(calls.json, { ok: false, delivered: false, reason: 'service_seat', error: SERVICE_SEAT_REFUSAL, agent: 'demo-svc' });
    assert.deepEqual(seen, ['inject:demo-svc']);          // never 'stored'
  }
  assert.equal(SERVICE_SEAT_REFUSAL, "This is a service, not an agent: it can't read messages.");
});

test('a force resend to a service seat is refused the same way (never a composer hold)', async () => {
  const seen: string[] = [];
  const { res, calls } = fakeRes();
  await handleAgentSend(deps(seen, REFUSED), req('demo-svc', { text: 'hello', force: true, client_caps: ['send-states'] }), res);
  assert.equal(calls.status, 403);
  assert.equal(calls.json.payload, undefined);
});

test('an agent seat sends as before', async () => {
  const seen: string[] = [];
  const { res, calls } = fakeRes();
  await handleAgentSend(deps(seen, { httpStatus: 200, ok: true, delivered: true, attempts: 1 }),
                        req('dev-demo', { text: 'hello', client_caps: ['send-states'] }), res);
  assert.equal(calls.status, 200);
  assert.deepEqual(seen, ['inject:dev-demo']);
});
