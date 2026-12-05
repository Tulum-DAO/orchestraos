/**
 * Named sends (send confirm under load, 2026-12-01): a send that carries client_send_id is written to the ledger
 * BEFORE it is typed, answers 202 `accepted` when the inject is slow, never types twice for the same id, and lands its
 * outcome on the ledger + the status stream. Drives handleNamedSend / handleSendStatus with fake req/res and a ledger
 * in a temp dir.
 *
 * Run: npx tsx --test src/routes/agent-send.named.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { join } from 'path';
import type { Request, Response } from 'express';
import { handleNamedSend, handleSendStatus, clientSendIdOf, type AgentSendDeps, type GatewayInjectResult,
         type SendLedgerDeps } from './agent-send.js';
import { SendLedger, reclaimable, stateOf } from '../lib/send-ledger.js';
import { testTmpDir } from '../lib/testTmp.js';
import type { SendEvent } from '../services/status-stream.js';

const ID = '00000000-0000-4000-8000-000000000042';

function req(body: Record<string, unknown>, opts: { headers?: Record<string, string>; params?: any } = {}): Request {
  return { params: opts.params || { id: 'gm' }, body, headers: opts.headers || {}, query: {} } as unknown as Request;
}

function fakeRes() {
  const calls: { status?: number; json?: any } = {};
  const res = {
    status(code: number) { calls.status = code; return res; },
    json(body: any) { calls.json = body; return res; },
  } as unknown as Response;
  return { res, calls };
}

function deps(gatewayInject: AgentSendDeps['gatewayInject']): AgentSendDeps {
  return {
    agentExists: () => true,
    resolveSession: (id: string) => `session-${id}`,
    gatewayInject,
    msgStoreSend: async () => ({ sent: true, id: 'msg_q1' }),
  };
}

const DELIVERED: GatewayInjectResult = { httpStatus: 200, ok: true, delivered: true, attempts: 1 };

function setup(acceptWaitMs = 200) {
  const ledger = new SendLedger(join(testTmpDir('send-ledger-'), 'state', 'send-ledger.db'));
  const events: SendEvent[] = [];
  const ld: SendLedgerDeps = { ledger: () => ledger, publish: (ev) => events.push(ev), acceptWaitMs };
  return { ledger, events, ld };
}

const body = (extra: Record<string, unknown> = {}) => ({ text: 'ship it', client_caps: ['send-states', 'send-accepted'], client_send_id: ID, ...extra });
const tick = (ms: number) => new Promise((r) => setTimeout(r, ms));

test('no client_send_id: exactly today\'s send (nothing written to the ledger)', async () => {
  const { ledger, events, ld } = setup();
  const { res, calls } = fakeRes();
  await handleNamedSend(deps(async () => DELIVERED), ld, req({ text: 'hi', client_caps: ['send-states'] }), res);
  assert.equal(calls.status, 200);
  assert.equal(calls.json.state, 'delivered');
  assert.equal(calls.json.client_send_id, undefined);
  assert.equal(events.length, 0);
  assert.equal(ledger.get('gm', ID), null);
});

test('a malformed client_send_id is a 400 and nothing is typed', async () => {
  const { ld } = setup();
  let typed = 0;
  const { res, calls } = fakeRes();
  await handleNamedSend(deps(async () => { typed++; return DELIVERED; }), ld, req(body({ client_send_id: 'x y' })), res);
  assert.equal(calls.status, 400);
  assert.equal(typed, 0);
  assert.equal(clientSendIdOf(req({}, { headers: { 'x-client-send-id': ID } })), ID, 'the header names a send too');
});

test('the send is on the ledger BEFORE anything is typed', async () => {
  const { ledger, ld } = setup();
  let atType: string | undefined;
  const { res } = fakeRes();
  await handleNamedSend(deps(async () => { atType = ledger.get('gm', ID)?.state; return DELIVERED; }), ld, req(body()), res);
  assert.equal(atType, 'accepted');
});

test('a quick inject answers its real outcome at once, and the ledger + stream say the same', async () => {
  const { ledger, events, ld } = setup();
  const { res, calls } = fakeRes();
  await handleNamedSend(deps(async () => DELIVERED), ld, req(body()), res);
  assert.equal(calls.status, 200);
  assert.equal(calls.json.state, 'delivered');
  assert.equal(calls.json.client_send_id, ID);
  assert.equal(ledger.get('gm', ID)?.state, 'delivered');
  assert.equal(events.length, 1);
  assert.deepEqual({ ...events[0], ts: undefined }, { seat: 'gm', client_send_id: ID, state: 'delivered', ts: undefined });
});

test('a slow inject answers 202 accepted at once; the outcome lands on the ledger and the stream when it finishes', async () => {
  const { ledger, events, ld } = setup(20);
  let release!: () => void;
  const slow = new Promise<void>((r) => { release = r; });
  const { res, calls } = fakeRes();
  const t0 = Date.now();
  await handleNamedSend(deps(async () => { await slow; return DELIVERED; }), ld, req(body()), res);
  assert.ok(Date.now() - t0 < 1000, 'answered without waiting for the inject');
  assert.equal(calls.status, 202);
  assert.deepEqual(calls.json, { state: 'accepted', client_send_id: ID });
  assert.equal(ledger.get('gm', ID)?.state, 'accepted');
  assert.equal(events.length, 0);
  release();
  await tick(20);
  assert.equal(ledger.get('gm', ID)?.state, 'delivered');
  assert.equal(events.length, 1);
  assert.equal(events[0].state, 'delivered');
  const s = fakeRes();
  handleSendStatus(ld, req({}, { params: { id: 'gm', sendId: ID } }), s.res);
  assert.equal(s.calls.status, 200);
  assert.equal(s.calls.json.state, 'delivered');
  assert.equal(s.calls.json.http_status, 200);
  assert.equal(s.calls.json.result.state, 'delivered', 'the full answer, as the route would have given it');
});

test('a retry of the same send never types it again: in flight -> 202, finished -> the same answer', async () => {
  const { ld } = setup(20);
  let typed = 0;
  let release!: () => void;
  const slow = new Promise<void>((r) => { release = r; });
  const d = deps(async () => { typed++; await slow; return DELIVERED; });
  await handleNamedSend(d, ld, req(body()), fakeRes().res);
  const again = fakeRes();
  await handleNamedSend(d, ld, req(body()), again.res);
  assert.equal(again.calls.status, 202);
  assert.equal(again.calls.json.replayed, true);
  release();
  await tick(20);
  const late = fakeRes();
  await handleNamedSend(d, ld, req(body()), late.res);
  assert.equal(late.calls.status, 200);
  assert.equal(late.calls.json.state, 'delivered');
  assert.equal(late.calls.json.replayed, true);
  assert.equal(typed, 1, 'typed once, whatever the client retried');
});

test('the same id for another agent is another send', async () => {
  const { ld } = setup();
  let typed = 0;
  const d = deps(async () => { typed++; return DELIVERED; });
  await handleNamedSend(d, ld, req(body()), fakeRes().res);
  await handleNamedSend(d, ld, req(body(), { params: { id: 'pm-x' } }), fakeRes().res);
  assert.equal(typed, 2);
});

test('an API restart mid-inject: the row becomes unconfirmed, and a retry is told "unknown", never retyped', async () => {
  const dir = testTmpDir('send-ledger-restart-');
  const path = join(dir, 'state', 'send-ledger.db');
  const before = new SendLedger(path);
  assert.equal(before.claim('gm', ID), null);
  before.close();
  const after = new SendLedger(path);
  assert.equal(after.get('gm', ID)?.state, 'unconfirmed');
  let typed = 0;
  const { res, calls } = fakeRes();
  await handleNamedSend(deps(async () => { typed++; return DELIVERED; }), { ledger: () => after }, req(body()), res);
  assert.equal(typed, 0);
  assert.equal(calls.status, 502);
  assert.equal(calls.json.state, 'unknown');
  assert.equal(calls.json.reason, 'unconfirmed');
});

test('a ledger that cannot be opened never blocks the send: it goes as an unnamed send', async () => {
  let typed = 0;
  const { res, calls } = fakeRes();
  const broken: SendLedgerDeps = { ledger: () => { throw new Error('SQLITE_CANTOPEN'); } };
  await handleNamedSend(deps(async () => { typed++; return DELIVERED; }), broken, req(body()), res);
  assert.equal(typed, 1);
  assert.equal(calls.status, 200);
  assert.equal(calls.json.state, 'delivered');
});

test('outcomes map to ledger states (gateway timeout, held, composer hold, refusal, durable write failure)', async () => {
  const { ledger, ld } = setup();
  const cases: Array<[string, GatewayInjectResult, string]> = [
    ['a1b2c3d4-timeout', { httpStatus: 0, ok: false, timedOut: true }, 'unknown'],
    ['a1b2c3d4-held', { httpStatus: 200, ok: true, held: true, message_id: 'msg_h1' }, 'held'],
    ['a1b2c3d4-draft', { httpStatus: 409, ok: false, composer_text: 'half typed', state: 'idle' }, 'composer_hold'],
  ];
  for (const [id, gw, want] of cases) {
    await handleNamedSend(deps(async () => gw), ld, req(body({ client_send_id: id })), fakeRes().res);
    assert.equal(ledger.get('gm', id)?.state, want, id);
  }
  assert.equal(stateOf(404, { ok: false, error: 'unknown agent' }), 'refused');
  assert.equal(stateOf(502, { state: 'held', reason: 'durable_write_failed' }), 'failed');
  assert.equal(stateOf(200, { state: 'queued' }), 'queued');
});

test('status of a send nobody made is a 404; a malformed id a 400', () => {
  const { ld } = setup();
  const a = fakeRes();
  handleSendStatus(ld, req({}, { params: { id: 'gm', sendId: ID } }), a.res);
  assert.equal(a.calls.status, 404);
  const b = fakeRes();
  handleSendStatus(ld, req({}, { params: { id: 'gm', sendId: '../x' } }), b.res);
  assert.equal(b.calls.status, 400);
});

test('a send that typed nothing may go again under the same id: the force retry after a composer hold', async () => {
  const { ledger, ld } = setup();
  let typed = 0;
  const d = deps(async (_s, _t, force) => {
    typed++;
    return force ? DELIVERED : { httpStatus: 409, ok: false, composer_text: 'half typed', state: 'idle' };
  });
  const first = fakeRes();
  await handleNamedSend(d, ld, req(body()), first.res);
  assert.equal(first.calls.status, 409);
  assert.equal(ledger.get('gm', ID)?.state, 'composer_hold');
  const forced = fakeRes();
  await handleNamedSend(d, ld, req(body({ force: true })), forced.res);
  assert.equal(forced.calls.status, 200, 'not the replayed 409');
  assert.equal(forced.calls.json.state, 'delivered');
  assert.equal(typed, 2);
  const after = fakeRes();
  await handleNamedSend(d, ld, req(body({ force: true })), after.res);
  assert.equal(after.calls.json.replayed, true);
  assert.equal(typed, 2, 'once delivered, never again');
});

test('a refused send (unknown agent) may go again under the same id once it can', async () => {
  const { ld } = setup();
  let known = false;
  let typed = 0;
  const d = { ...deps(async () => { typed++; return DELIVERED; }), agentExists: () => known };
  const a = fakeRes();
  await handleNamedSend(d, ld, req(body()), a.res);
  assert.equal(a.calls.status, 404);
  known = true;
  const b = fakeRes();
  await handleNamedSend(d, ld, req(body()), b.res);
  assert.equal(b.calls.status, 200);
  assert.equal(typed, 1);
});

test('a client without send-states keeps today\'s answers: its id is ignored, nothing on the ledger', async () => {
  const { ledger, ld } = setup(20);
  let release!: () => void;
  const slow = new Promise<void>((r) => { release = r; });
  const { res, calls } = fakeRes();
  const p = handleNamedSend(deps(async () => { await slow; return DELIVERED; }), ld,
                            req({ text: 'ship it', client_send_id: ID }), res);
  await tick(60);
  assert.equal(calls.status, undefined, 'no 202 for a legacy client: it waits for the real answer');
  release();
  await p;
  assert.equal(calls.status, 200);
  assert.equal(calls.json.ok, true);
  assert.equal(ledger.get('gm', ID), null);
});

test('a ledger that fails on the retry still never types a send it already holds', async () => {
  const { ledger, ld } = setup();
  let typed = 0;
  const d = deps(async () => { typed++; return DELIVERED; });
  await handleNamedSend(d, ld, req(body()), fakeRes().res);
  const flaky: SendLedgerDeps = { ledger: () => ({
    claim: () => { throw new Error('SQLITE_BUSY'); },
    finish: ledger.finish.bind(ledger),
    get: ledger.get.bind(ledger),
  }) };
  const r = fakeRes();
  await handleNamedSend(d, flaky, req(body()), r.res);
  assert.equal(typed, 1);
  assert.equal(r.calls.json.replayed, true);
});

test('only states where nothing was typed are ever claimed again', () => {
  const { ledger } = setup();
  const cases: Array<[number, Record<string, unknown>, boolean]> = [
    [400, { error: 'agent id and (text or attachments) required' }, true],          // refused
    [409, { busy: true, composer_text: 'draft' }, true],                             // composer_hold
    [502, { state: 'held', reason: 'durable_write_failed' }, true],                  // failed, nothing stored or typed
    [200, { state: 'delivered' }, false],
    [200, { state: 'queued' }, false],
    [200, { state: 'held' }, false],
    [502, { state: 'unknown', reason: 'gateway_timeout' }, false],                   // typed, not confirmed
    [500, { ok: false, error: 'internal error' }, false],                            // failed with no reason
  ];
  cases.forEach(([status, result, again], i) => {
    const id = `reclaim-case-${i}`;
    assert.equal(ledger.claim('gm', id), null);
    ledger.finish('gm', id, status, result);
    assert.equal(ledger.claim('gm', id) === null, again, `${status} ${JSON.stringify(result)}`);
  });
  assert.equal(reclaimable({ state: 'unconfirmed', result: null }), false);
  assert.equal(reclaimable({ state: 'failed', result: { reason: 'durable_write_failed' } }), true);
});

test('today\'s client (send-states, no send-accepted): written first and never retyped, but never a 202', async () => {
  const { ledger, ld } = setup(20);
  let typed = 0;
  let release!: () => void;
  const slow = new Promise<void>((r) => { release = r; });
  const d = deps(async () => { typed++; await slow; return DELIVERED; });
  const r64 = { text: 'ship it', client_caps: ['send-states'], client_send_id: ID };
  const first = fakeRes();
  const p = handleNamedSend(d, ld, req(r64), first.res);
  await tick(60);
  assert.equal(first.calls.status, undefined, 'no 202: it waits for the real answer');
  assert.equal(ledger.get('gm', ID)?.state, 'accepted', 'but the row is there before the answer');
  const again = fakeRes();
  await handleNamedSend(d, ld, req(r64), again.res);
  assert.equal(again.calls.status, 502, 'in flight: the unknown it already handles (check the transcript)');
  assert.equal(again.calls.json.state, 'unknown');
  assert.equal(again.calls.json.reason, 'in_flight');
  release();
  await p;
  assert.equal(first.calls.status, 200);
  assert.equal(first.calls.json.state, 'delivered');
  assert.equal(typed, 1);
});

// gm msg_40aa99c8 (12-04): Shaw's send landed in a gateway restart window, was parked as mail (msg_...) and delivered
// 3.5 s later by the send-time path, but GET /send/<client_send_id> said "queued" for ever: the ledger is never told.
test('a parked send reads as delivered once its mail row was delivered, never "queued" for ever', async () => {
  const { ledger, ld } = setup();
  const unreachable: GatewayInjectResult = { httpStatus: 0, ok: false, unreachable: true, error: 'fetch failed' };
  await handleNamedSend(deps(async () => unreachable), ld, req(body()), fakeRes().res);
  assert.equal(ledger.get('gm', ID)?.state, 'queued');
  const rows: Record<string, { status: string; delivered_at: string | null }> = {
    msg_q1: { status: 'pending', delivered_at: null } };
  const seen: string[] = [];
  const withMail: SendLedgerDeps = { ...ld, messageDelivery: (agent, id) => { seen.push(`${agent}/${id}`); return rows[id] ?? null; } };
  const before = fakeRes();
  handleSendStatus(withMail, req({}, { params: { id: 'gm', sendId: ID } }), before.res);
  assert.equal(before.calls.json.state, 'queued');
  assert.equal(before.calls.json.delivered_at, undefined);
  // A stuck inject requeued keeps its delivered_at: in flight or given up on, it was never received.
  for (const status of ['pending', 'processing', 'failed', 'dead_letter', 'expired']) {
    rows.msg_q1 = { status, delivered_at: '2026-12-04T21:34:48.343674+00:00' };
    const stale = fakeRes();
    handleSendStatus(withMail, req({}, { params: { id: 'gm', sendId: ID } }), stale.res);
    assert.equal(stale.calls.json.state, 'queued', status);
  }
  seen.length = 1;
  rows.msg_q1 = { status: 'acknowledged', delivered_at: '2026-12-04T21:34:48.343674+00:00' };
  const after = fakeRes();
  handleSendStatus(withMail, req({}, { params: { id: 'gm', sendId: ID } }), after.res);
  assert.equal(after.calls.status, 200);
  assert.equal(after.calls.json.state, 'delivered');
  assert.equal(after.calls.json.delivered_at, '2026-12-04T21:34:48.343674+00:00');
  assert.equal(before.calls.json.result.message_id, 'msg_q1');         // the route's answer, as it was, but:
  assert.equal(after.calls.json.result.message_id, undefined);           // no Send now on a delivered msg_ bubble
  // grok on 76c4a503: the dashboard (sendAccepted.ts rowAnswer) spreads result after state, so result.state wins.
  assert.equal(after.calls.json.result.state, 'delivered');
  assert.equal(after.calls.json.result.delivered_at, '2026-12-04T21:34:48.343674+00:00');
  // grok on a1133430: the live chip keys on outcome first (kindFor: outcome "held" = the Queued chip).
  assert.equal(after.calls.json.result.outcome, undefined);
  assert.equal(before.calls.json.result.outcome, 'held');
  assert.equal(ledger.get('gm', ID)?.result?.state, 'queued');          // the ledger row itself is unchanged
  assert.deepEqual(seen, ['gm/msg_q1', 'gm/msg_q1']);
});

test('only a parked mail id is looked up: a delivered send, a steer id or an unreadable store keep their state', async () => {
  const { ledger, ld } = setup();
  await handleNamedSend(deps(async () => DELIVERED), ld, req(body()), fakeRes().res);
  const asked: string[] = [];
  const throws: SendLedgerDeps = { ...ld, messageDelivery: (_a, id) => { asked.push(id); throw new Error('db locked'); } };
  const done = fakeRes();
  handleSendStatus(throws, req({}, { params: { id: 'gm', sendId: ID } }), done.res);
  assert.equal(done.calls.json.state, 'delivered');
  assert.deepEqual(asked, []);
  const other = '00000000-0000-4000-8000-000000000043';
  const unreachable: GatewayInjectResult = { httpStatus: 0, ok: false, unreachable: true, error: 'fetch failed' };
  await handleNamedSend(deps(async () => unreachable), ld, req(body({ client_send_id: other })), fakeRes().res);
  const broken = fakeRes();
  handleSendStatus(throws, req({}, { params: { id: 'gm', sendId: other } }), broken.res);
  assert.equal(broken.calls.status, 200);
  assert.equal(broken.calls.json.state, 'queued');
  assert.deepEqual(asked, ['msg_q1']);
  assert.equal(ledger.get('gm', other)?.state, 'queued');
});
