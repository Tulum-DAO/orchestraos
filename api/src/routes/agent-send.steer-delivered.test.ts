/**
 * A queued send went into the agent (gm msg_87f564c9, 2026-12-22): the gateway reports it on /agents (steer_delivered),
 * the status-stream poll hands each new one here once, and the named send that carries that message_id goes out as a
 * `send` event with message_id + delivered_at, so the Queued chip goes. GET /:id/send/:sendId says delivered too, asking
 * the gateway once when this process never saw the event (a restarted API). The ledger row is never rewritten.
 *
 * Run: npx tsx --test src/routes/agent-send.steer-delivered.test.ts   (from api/)
 */
import { test, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { join } from 'path';
import type { Request, Response } from 'express';
import { handleNamedSend, handleSendStatus, handleSteerDelivered, resetSteerDelivered, type AgentSendDeps,
         type GatewayInjectResult, type SendLedgerDeps } from './agent-send.js';
import { SendLedger } from '../lib/send-ledger.js';
import { testTmpDir } from '../lib/testTmp.js';
import type { SendEvent } from '../services/status-stream.js';

const ID = '00000000-0000-4000-8000-000000000091';
const STQ = 'stq_00000000000000bb';
const AT = 1766433600;                      // epoch s

function req(body: Record<string, unknown>, params: any = { id: 'gm' }): Request {
  return { params, body, headers: {}, query: {} } as unknown as Request;
}
function fakeRes() {
  const calls: { status?: number; json?: any } = {};
  const res = {
    status(code: number) { calls.status = code; return res; },
    json(body: any) { calls.json = body; return res; },
  } as unknown as Response;
  return { res, calls };
}
const STEERED: GatewayInjectResult = { httpStatus: 200, ok: true, delivered: true, attempts: 1, outcome: 'delivered-steer',
                                       message_id: STQ, state: 'working' };
function sendDeps(gw: GatewayInjectResult): AgentSendDeps {
  return { agentExists: () => true, resolveSession: (id) => `session-${id}`, gatewayInject: async () => gw,
           msgStoreSend: async () => ({ sent: true, id: 'msg_x' }) };
}
async function setup(gw: GatewayInjectResult = STEERED, extra: Partial<SendLedgerDeps> = {}) {
  const ledger = new SendLedger(join(testTmpDir('steer-delivered-'), 'state', 'send-ledger.db'));
  const events: SendEvent[] = [];
  const ld: SendLedgerDeps = { ledger: () => ledger, publish: (ev) => events.push(ev), acceptWaitMs: 500, ...extra };
  const send = fakeRes();
  await handleNamedSend(sendDeps(gw), ld, req({ text: 'ship it', client_caps: ['send-states', 'send-accepted'], client_send_id: ID }),
                        send.res);
  assert.equal(send.calls.json.outcome, gw.outcome);
  events.length = 0;
  return { ledger, events, ld };
}
async function status(ld: SendLedgerDeps) {
  const r = fakeRes();
  await handleSendStatus(ld, req({}, { id: 'gm', sendId: ID }), r.res);
  return r.calls;
}

beforeEach(() => resetSteerDelivered());

test('a queued send that went publishes one send event with its message_id and when, and no words', async () => {
  const { ld, events } = await setup();
  handleSteerDelivered(ld, STQ, AT);
  assert.equal(events.length, 1);
  const ev = events[0];
  assert.deepEqual({ ...ev, ts: undefined }, { seat: 'gm', client_send_id: ID, state: 'delivered', message_id: STQ,
                                               delivered_at: new Date(AT * 1000).toISOString(), ts: undefined });
  assert.ok(!JSON.stringify(ev).includes('ship it'));
});

test('an id no named send carries, or a malformed one, publishes nothing', async () => {
  const { ld, events } = await setup();
  handleSteerDelivered(ld, 'stq_00000000000000cc', AT);
  handleSteerDelivered(ld, 'msg_123', AT);
  handleSteerDelivered(ld, STQ, Number.NaN);
  assert.deepEqual(events, []);
});

test('a row whose answer was not a queued steer is never published as one, even carrying the id', async () => {
  const { ld, ledger, events } = await setup();
  const other = '00000000-0000-4000-8000-000000000092';
  ledger.claim('gm', other);
  ledger.finish('gm', other, 200, { state: 'delivered', outcome: 'delivered-now', message_id: 'stq_00000000000000dd' });
  handleSteerDelivered(ld, 'stq_00000000000000dd', AT);
  assert.deepEqual(events, []);
});

test('after the event, GET says delivered and drops the outcome and id the Queued chip keys on', async () => {
  const { ld, ledger } = await setup();
  const before = (await status(ld)).json;
  assert.equal(before.result.outcome, 'delivered-steer', 'still queued: the chip stays');
  handleSteerDelivered(ld, STQ, AT);
  const after = (await status(ld)).json;
  assert.equal(after.state, 'delivered');
  assert.equal(after.delivered_at, new Date(AT * 1000).toISOString());
  assert.equal(after.result.outcome, undefined);
  assert.equal(after.result.message_id, undefined);
  assert.equal(ledger.get('gm', ID)!.result!.outcome, 'delivered-steer', 'the ledger row is never rewritten');
});

test('a process that never saw the event asks the gateway once, then remembers', async () => {
  const asked: string[] = [];
  const { ld } = await setup(STEERED, { steerSentAt: async (agent, mid) => { asked.push(`${agent} ${mid}`); return AT; } });
  assert.equal((await status(ld)).json.state, 'delivered');
  assert.equal((await status(ld)).json.state, 'delivered');
  assert.deepEqual(asked, [`gm ${STQ}`]);
});

test('a gateway that cannot say leaves the send as it was', async () => {
  const { ld } = await setup(STEERED, { steerSentAt: async () => null });
  const got = (await status(ld)).json;
  assert.equal(got.result.outcome, 'delivered-steer');
  assert.equal(got.delivered_at, undefined);
});
