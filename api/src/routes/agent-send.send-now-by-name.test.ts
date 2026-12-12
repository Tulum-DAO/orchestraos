/**
 * Send-now by client_send_id (Shaw 2026-12-11, gm msg_302fca9a: "instant sending the moment that button is clicked").
 * A press on a send the API answered 202 accepted (still being typed, no message id yet) names it by client_send_id:
 * it is armed and fires the moment the inject returns, never after the client polls for the id. One action per send.
 * Drives handleNamedSend / handleSendNowByClientId / handleSendStatus with fake req/res and a ledger in a temp dir.
 *
 * Run: npx tsx --test src/routes/agent-send.send-now-by-name.test.ts   (from api/)
 */
import { test, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { join } from 'path';
import type { Request, Response } from 'express';
import { handleNamedSend, handleSendNowByClientId, handleSendStatus, resetSendNowIntents, type AgentSendDeps,
         type AgentSendNowDeps, type GatewayInjectResult, type GatewaySendNowResult, type SendLedgerDeps } from './agent-send.js';
import { SendLedger } from '../lib/send-ledger.js';
import { testTmpDir } from '../lib/testTmp.js';
import type { SendEvent } from '../services/status-stream.js';

const ID = '00000000-0000-4000-8000-000000000077';
const STQ = 'stq_00000000000000aa';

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
const tick = (ms: number) => new Promise((r) => setTimeout(r, ms));

/** An inject that returns only when the test lets it (the API still typing his message). */
function slowInject() {
  let release!: (gw: GatewayInjectResult) => void;
  const done = new Promise<GatewayInjectResult>((r) => { release = r; });
  return { inject: (async () => done) as AgentSendDeps['gatewayInject'], release };
}
function sendDeps(inject: AgentSendDeps['gatewayInject'], mailId = 'msg_held_1'): AgentSendDeps {
  return { agentExists: () => true, resolveSession: (id) => `session-${id}`, gatewayInject: inject,
           msgStoreSend: async () => ({ sent: true, id: mailId }) };
}
function nowDeps(log: string[], sendNow: GatewaySendNowResult = { httpStatus: 200, body: { outcome: 'delivered-now', step_ended: 'none' } }): AgentSendNowDeps {
  return {
    agentExists: () => true,
    resolveSession: (id) => `session-${id}`,
    gatewaySendNow: async (_s, mid) => { log.push(`send-now ${mid}`); return sendNow; },
    deliverNow: async (_s, mid) => { log.push(`deliver-now ${mid}`); return { status: 200, body: { ok: true, delivered: 1 } }; },
  };
}
function setup() {
  const ledger = new SendLedger(join(testTmpDir('send-now-name-'), 'state', 'send-ledger.db'));
  const events: SendEvent[] = [];
  const ld: SendLedgerDeps = { ledger: () => ledger, publish: (ev) => events.push(ev), acceptWaitMs: 20 };
  return { ledger, events, ld };
}
const sendBody = { text: 'ship it', client_caps: ['send-states', 'send-accepted'], client_send_id: ID };
const STEERED: GatewayInjectResult = { httpStatus: 200, ok: true, delivered: true, attempts: 1, outcome: 'delivered-steer', message_id: STQ, state: 'working' };

beforeEach(() => resetSendNowIntents());

test('a press while his message is still being typed is armed at once and fires the moment it lands: one send-now', async () => {
  const { ld, events } = setup();
  const log: string[] = [];
  const slow = slowInject();
  const send = fakeRes();
  const sending = handleNamedSend(sendDeps(slow.inject), ld, req(sendBody), send.res);
  await sending;
  assert.equal(send.calls.status, 202, 'the send is still being typed');

  const press = fakeRes();
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: ID }), press.res);
  assert.equal(press.calls.status, 202);
  assert.equal(press.calls.json.outcome, 'armed');
  assert.deepEqual(log, [], 'nothing to send before the words are in the queue');

  slow.release(STEERED);
  await tick(20);
  assert.deepEqual(log, [`send-now ${STQ}`], 'fired at the landing, with no client poll in between');
  const status = fakeRes();
  handleSendStatus(ld, req({}, { id: 'gm', sendId: ID }), status.res);
  assert.deepEqual(status.calls.json.send_now, { state: 'done', http_status: 200, outcome: 'delivered-now', step_ended: 'none',
    also_submitted: [], also_submitted_kinds: [] });
  assert.ok(events.some((e) => e.client_send_id === ID && e.send_now === 'delivered-now'), 'the stream says what it did');
});

test('a double press is one send: the second replays, armed or done', async () => {
  const { ld } = setup();
  const log: string[] = [];
  const slow = slowInject();
  await handleNamedSend(sendDeps(slow.inject), ld, req(sendBody), fakeRes().res);
  const p1 = fakeRes(); const p2 = fakeRes();
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: ID }), p1.res);
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: ID }), p2.res);
  assert.equal(p2.calls.status, 202);
  assert.equal(p2.calls.json.replayed, true);
  slow.release(STEERED);
  await tick(20);
  const p3 = fakeRes();
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: ID }), p3.res);
  assert.equal(p3.calls.json.outcome, 'delivered-now');
  assert.equal(p3.calls.json.replayed, true);
  assert.deepEqual(log, [`send-now ${STQ}`], 'one send-now for three presses');
});

test('a press after the send landed acts at once on what it became', async () => {
  const { ld } = setup();
  const log: string[] = [];
  await handleNamedSend(sendDeps(async () => STEERED), ld, req(sendBody), fakeRes().res);
  const press = fakeRes();
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: ID }), press.res);
  assert.equal(press.calls.status, 200);
  assert.equal(press.calls.json.outcome, 'delivered-now');
  assert.equal(press.calls.json.message_id, STQ);
  assert.deepEqual(log, [`send-now ${STQ}`]);
});

test('a send that became held mail goes to deliver-now for that message, never send-now', async () => {
  const { ld } = setup();
  const log: string[] = [];
  const slow = slowInject();
  await handleNamedSend(sendDeps(slow.inject, 'msg_held_9'), ld, req(sendBody), fakeRes().res);
  const press = fakeRes();
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: ID }), press.res);
  assert.equal(press.calls.json.outcome, 'armed');
  slow.release({ httpStatus: 409, ok: false, state: 'working', reason: 'busy' } as GatewayInjectResult);
  await tick(20);
  assert.deepEqual(log, ['deliver-now msg_held_9']);
});

test('a send already submitted (a free pane) needs nothing more', async () => {
  const { ld } = setup();
  const log: string[] = [];
  await handleNamedSend(sendDeps(async () => ({ httpStatus: 200, ok: true, delivered: true, attempts: 1, outcome: 'delivered-now' })),
    ld, req(sendBody), fakeRes().res);
  const press = fakeRes();
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: ID }), press.res);
  assert.equal(press.calls.json.outcome, 'already-sent');
  assert.deepEqual(log, []);
});

test('a send re-run under the same name (e.g. Overwrite draft & send) gets its own press: never the old answer', async () => {
  const { ld, events } = setup();
  const log: string[] = [];
  const slow = slowInject();
  await handleNamedSend(sendDeps(slow.inject), ld, req(sendBody), fakeRes().res);
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: ID }), fakeRes().res);
  // A draft sat in the composer: nothing typed, the row is reclaimable; the armed press answers not-queued.
  slow.release({ httpStatus: 409, ok: false, composer_text: 'his draft', state: 'idle' } as GatewayInjectResult);
  await tick(20);
  assert.deepEqual(log, []);
  await handleNamedSend(sendDeps(async () => STEERED), ld, req({ ...sendBody, force: true }), fakeRes().res);
  const press = fakeRes();
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: ID }), press.res);
  assert.equal(press.calls.json.outcome, 'delivered-now');
  assert.equal(press.calls.json.replayed, undefined);
  assert.deepEqual(log, [`send-now ${STQ}`], 'one send-now, for the attempt that queued');
  assert.ok(events.some((e) => e.send_now === 'delivered-now'), 'a press that acts at once is on the stream too');
});

test('send_now on the status read says why: a refused press carries reason + error, a delivered one its step facts', async () => {
  const { ld } = setup();
  const log: string[] = [];
  const slow = slowInject();
  await handleNamedSend(sendDeps(slow.inject), ld, req(sendBody), fakeRes().res);
  await handleSendNowByClientId(nowDeps(log, { httpStatus: 423, body: { outcome: 'refused', reason: 'draft-in-composer',
    error: 'Someone is typing in that pane; nothing was sent.' } }), ld, req({ client_send_id: ID }), fakeRes().res);
  slow.release(STEERED);
  await tick(20);
  const refused = fakeRes();
  handleSendStatus(ld, req({}, { id: 'gm', sendId: ID }), refused.res);
  assert.deepEqual(refused.calls.json.send_now, { state: 'done', http_status: 423, outcome: 'refused', reason: 'draft-in-composer',
    error: 'Someone is typing in that pane; nothing was sent.' });

  resetSendNowIntents();
  const ID2 = '00000000-0000-4000-8000-000000000078';
  await handleNamedSend(sendDeps(async () => STEERED), ld, req({ ...sendBody, client_send_id: ID2 }), fakeRes().res);
  await handleSendNowByClientId(nowDeps(log, { httpStatus: 200, body: { outcome: 'delivered-now', step_ended: 'truncated',
    also_submitted: ['stq_00000000000000bb'], also_submitted_kinds: ['task-notification'] } }), ld, req({ client_send_id: ID2 }), fakeRes().res);
  const sent = fakeRes();
  handleSendStatus(ld, req({}, { id: 'gm', sendId: ID2 }), sent.res);
  assert.deepEqual(sent.calls.json.send_now, { state: 'done', http_status: 200, outcome: 'delivered-now', step_ended: 'truncated',
    also_submitted: ['stq_00000000000000bb'], also_submitted_kinds: ['task-notification'] });
});

test('send_now keeps only well-formed detail: a hostile deliver-now body is filtered and capped; none = the plain shape', async () => {
  const { ld } = setup();
  const log: string[] = [];
  const hostile: AgentSendNowDeps = { ...nowDeps(log), deliverNow: async () => ({ status: 409, body: {
    outcome: 'r'.repeat(100), reason: 7, error: 'e'.repeat(1000), step_ended: 'paused',
    also_submitted: ['stq_XYZ', 3, 'stq_00000000000000cc'], also_submitted_kinds: ['x'.repeat(100), 5] } }) };
  await handleNamedSend(sendDeps(async () => ({ httpStatus: 409, ok: false, state: 'working', reason: 'busy' } as GatewayInjectResult), 'msg_held_5'),
    ld, req(sendBody), fakeRes().res);
  await handleSendNowByClientId(hostile, ld, req({ client_send_id: ID }), fakeRes().res);
  const st = fakeRes();
  handleSendStatus(ld, req({}, { id: 'gm', sendId: ID }), st.res);
  assert.deepEqual(st.calls.json.send_now, { state: 'done', http_status: 409, outcome: 'r'.repeat(40), error: 'e'.repeat(400),
    also_submitted: ['stq_00000000000000cc'], also_submitted_kinds: ['x'.repeat(40)] });

  resetSendNowIntents();
  const ID3 = '00000000-0000-4000-8000-000000000079';
  await handleNamedSend(sendDeps(async () => ({ httpStatus: 200, ok: true, delivered: true, attempts: 1, outcome: 'delivered-now' })),
    ld, req({ ...sendBody, client_send_id: ID3 }), fakeRes().res);
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: ID3 }), fakeRes().res);
  const plain = fakeRes();
  handleSendStatus(ld, req({}, { id: 'gm', sendId: ID3 }), plain.res);
  assert.deepEqual(plain.calls.json.send_now, { state: 'done', http_status: 200, outcome: 'already-sent' });
});

test('unknown, malformed, or not in flight here: nothing is sent', async () => {
  const { ledger, ld } = setup();
  const log: string[] = [];
  const a = fakeRes();
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: ID }), a.res);
  assert.equal(a.calls.status, 404);
  assert.equal(a.calls.json.outcome, 'unknown-id');
  const b = fakeRes();
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: 'x y' }), b.res);
  assert.equal(b.calls.status, 400);
  // On the ledger as accepted, but no inject of this process is typing it (an API restart in between).
  ledger.claim('gm', ID);
  const c = fakeRes();
  await handleSendNowByClientId(nowDeps(log), ld, req({ client_send_id: ID }), c.res);
  assert.equal(c.calls.status, 409);
  assert.equal(c.calls.json.reason, 'unconfirmed');
  assert.deepEqual(log, []);
});
