// A named send declares client_caps 'send-accepted'.
// the composer declares client_caps 'send-accepted'; a 202 {state:'accepted'} means the server saved the send and is
// typing it. The bubble shows Queued at once and is resolved from the server's status (GET /send/:client_send_id),
// never from a guess: red only when that status says the send failed or was refused.
import { test, mock, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { sendFromComposer, UNCONFIRMED_TIP, PROBE_READ_MS } from './agentSendFlow.ts';
import { usePendingSends } from '../stores/pendingSends.ts';
import { sendToAgent } from './agentSend.ts';
import { rowAnswer, ACCEPTED_TIP } from './sendAccepted.ts';
import { afterIdle, pendingFields, IDLE_BACKSTOP_MS, type PendingAnswer, type PendingSend } from './pendingSends.ts';
import { readFileSync } from 'node:fs';

const src = (p: string) => readFileSync(new URL(`../${p}`, import.meta.url), 'utf8');

const realFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = realFetch; mock.timers.reset(); });
const turn = () => new Promise<void>((r) => setImmediate(r));
const ID = 'send-0123456789';
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

/** POST /send answers 202 accepted; GET /send/:id answers rows[i] in turn (the last one repeats); no transcript rows. */
function acceptingServer(rows: Array<{ status: number; body?: unknown }>) {
  const calls: string[] = [];
  let i = 0;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    const u = String(url);
    calls.push(`${init?.method || 'GET'} ${u}`);
    if (u.includes('/transcript')) return json({ items: [] });
    if (init?.method === 'POST' && /\/send$/.test(u)) return json({ state: 'accepted', client_send_id: ID }, 202);
    if (u.includes(`/send/${ID}`)) { const r = rows[Math.min(i++, rows.length - 1)]; return json(r.body ?? { error: 'not found' }, r.status); }
    return json({}, 404);
  }) as typeof fetch;
  return calls;
}
async function send(seconds: number) {
  // Date too: the confirm window is counted on the clock
  mock.timers.enable({ apis: ['setTimeout', 'Date'], now: 1_000_000 });
  const accepted: PendingAnswer[] = [];
  let done: Awaited<ReturnType<typeof sendFromComposer>> | undefined;
  void sendFromComposer('pm-demo', { text: 'Update', attachments: [] },
    { force: false, clientSendId: ID, onAccepted: (p) => accepted.push(p) }).then((r) => { done = r; });
  for (let s = 0; s < seconds * 10 && !done; s++) { await turn(); mock.timers.tick(100); await turn(); }
  return { done, accepted };
}
const row = (state: string, http_status?: number, result?: unknown) =>
  ({ status: 200, body: { client_send_id: ID, state, ...(http_status ? { http_status } : {}), ...(result ? { result } : {}) } });

test('a named send declares send-accepted (body and header), with send-states', async () => {
  let seen: { body?: { client_caps?: string[]; client_send_id?: string }; caps?: string | null } = {};
  globalThis.fetch = (async (_u: string, init?: RequestInit) => {
    seen = { body: JSON.parse(String(init?.body)), caps: new Headers(init?.headers).get('X-Client-Capabilities') };
    return json({ state: 'delivered' });
  }) as typeof fetch;
  await sendToAgent('pm-demo', { text: 'hi' }, { clientSendId: ID });
  assert.deepEqual(seen.body.client_caps, ['send-states', 'send-accepted']);
  assert.equal(seen.caps, 'send-states,send-accepted');
  assert.equal(seen.body.client_send_id, ID);
  // an unnamed send (a /compact, the detail panel) has no id to read back: it never asks for a 202
  await sendToAgent('pm-demo', { text: '/compact' });
  assert.deepEqual(seen.body.client_caps, ['send-states']);
  assert.equal(seen.caps, 'send-states');
});

test('202 accepted: Queued at once, then delivered from the status read (not red, not unconfirmed)', async () => {
  const calls = acceptingServer([row('accepted'), row('delivered', 200,
    { state: 'delivered', agent_state: 'idle', outcome: 'delivered-now', sent_text: 'Update', client_send_id: ID })]);
  const { done, accepted } = await send(10);
  assert.deepEqual(accepted, [{ text: 'Update', kind: 'sent', tooltip: ACCEPTED_TIP, accepted: true }]);
  assert.ok(done, 'settled');
  assert.equal(done.ok, true);
  assert.equal(done.pending?.kind, 'sent');
  assert.equal(done.pending?.tooltip, undefined);
  assert.ok(calls.some((c) => c === `GET /api/agents/pm-demo/send/${ID}`), 'the status was read by its id');
});

test('202 then the status says refused: red, the words go back (never Queued)', async () => {
  acceptingServer([row('refused', 400, { error: 'Agent is not running' })]);
  const { done, accepted } = await send(10);
  assert.equal(accepted.length, 1);
  assert.equal(done?.ok, false);
  assert.equal(done?.pending, undefined);
  assert.equal(done?.note, 'Agent is not running');
});

test('202 then failed (5xx): red', async () => {
  acceptingServer([row('failed', 502, { state: 'held', reason: 'durable_write_failed' })]);
  const { done } = await send(10);
  assert.equal(done?.ok, false);
  assert.equal(done?.pending, undefined);
});

test('202 then composer_hold (409 with the payload): the refusal panel, nothing sent', async () => {
  acceptingServer([row('composer_hold', 409, { busy: true, composer_text: 'draft', payload: { text: 'Update' } })]);
  const { done } = await send(10);
  assert.equal(done?.refused, true);
  assert.equal(done?.ok, false);
  assert.equal(done?.composer_text, 'draft');
});

test('202 then held: the held bubble', async () => {
  acceptingServer([row('held', 200, { state: 'held', reason: 'menu_open', sent_text: 'Update' })]);
  const { done } = await send(10);
  assert.equal(done?.held, true);
  assert.equal(done?.pending?.kind, 'held');
});

test('a 404 status read (row not visible yet) keeps waiting, then resolves', async () => {
  acceptingServer([{ status: 404 }, { status: 404 }, row('delivered', 200, { state: 'delivered', agent_state: 'idle', sent_text: 'Update' })]);
  const { done } = await send(15);
  assert.equal(done?.ok, true);
  assert.equal(done?.pending?.tooltip, undefined);
});

test('still accepted after the confirm window: Queued and unconfirmed, never red', async () => {
  acceptingServer([row('accepted')]);
  const { done } = await send(75);
  assert.ok(done, 'settled');
  assert.equal(done.ok, true);
  assert.equal(done.pending?.kind, 'sent');
  assert.equal(done.pending?.tooltip, UNCONFIRMED_TIP);
});

test('unconfirmed (the API restarted mid-typing): Queued and unconfirmed, never red', async () => {
  acceptingServer([row('unconfirmed')]);
  const { done } = await send(10);
  assert.equal(done?.ok, true);
  assert.equal(done?.pending?.tooltip, UNCONFIRMED_TIP);
});

test('a 202 with no id to read by is unconfirmed, never "Not sent."', async () => {
  globalThis.fetch = (async (url: string) => String(url).includes('/transcript') ? json({ items: [] })
    : json({ state: 'accepted' }, 202)) as typeof fetch;
  mock.timers.enable({ apis: ['setTimeout'] });
  let done: Awaited<ReturnType<typeof sendFromComposer>> | undefined;
  void sendFromComposer('pm-demo', { text: 'Update', attachments: [] }, { force: false }).then((r) => { done = r; });
  for (let s = 0; s < 100 && !done; s++) { await turn(); mock.timers.tick(100); await turn(); }
  assert.equal(done?.ok, true);
  assert.equal(done?.pending?.tooltip, UNCONFIRMED_TIP);
});

test('rowAnswer: the stored POST answer with its status; accepted is not an answer yet', () => {
  assert.equal(rowAnswer({ client_send_id: ID, state: 'accepted' }), null);
  // the row of a send still being typed may carry its 202 body: still not an answer (else it would read as Not sent)
  assert.equal(rowAnswer({ client_send_id: ID, state: 'accepted', http_status: 202, result: { state: 'accepted', client_send_id: ID } }), null);
  assert.deepEqual(rowAnswer({ client_send_id: ID, state: 'delivered', http_status: 200, result: { state: 'delivered', agent_state: 'idle' } }),
    { httpStatus: 200, state: 'delivered', agent_state: 'idle' });
  assert.deepEqual(rowAnswer({ client_send_id: ID, state: 'queued', http_status: 200, result: { reason: 'busy' } }),
    { httpStatus: 200, state: 'queued', reason: 'busy' });
  assert.deepEqual(rowAnswer({ client_send_id: ID, state: 'unknown' }), { httpStatus: 502, state: 'unknown', reason: 'unverified_submit' });
  assert.deepEqual(rowAnswer({ client_send_id: ID, state: 'unconfirmed' }), { httpStatus: 502, state: 'unknown', reason: 'unconfirmed' });
  assert.equal(rowAnswer({ client_send_id: ID, state: 'failed' })?.httpStatus, 500);
  assert.equal(rowAnswer({ client_send_id: ID, state: 'refused' })?.httpStatus, 400);
});

test('wiring: a normal send shows its bubble before the request, and a failure does not keep the id', () => {
  const box = src('components/chat/ChatInput.tsx');
  const normal = box.slice(box.indexOf('if (!force) {'), box.indexOf('const forcedId'));
  assert.ok(normal.indexOf("kind: 'sending'") >= 0 && normal.indexOf("kind: 'sending'") < normal.indexOf('res = await onSend'), 'the bubble exists before the request');
  assert.match(normal, /putBack\(!res\.forgetSendId\)/);
  assert.match(normal, /const live = controlled \? getTextRef\.current\(\) : readDraft\(agentId\)\.text;/);
  assert.match(box, /useEffect\(\(\) => \{ forgetIfEdited\(agentId, text\); \}, \[agentId, text\]\);/);
  assert.match(src('stores/pendingSends.ts'), /p\.kind === 'sending' && patch\.kind && patch\.kind !== 'sending'/);
  assert.match(src('lib/pendingSends.ts'), /p\.kind === 'sending' \|\| p\.accepted \|\| p\.unconfirmed/);
});

test('wiring: the chat box turns its sending bubble Queued on accepted; both composers pass it through', () => {
  const box = src('components/chat/ChatInput.tsx');
  assert.match(box, /const onAccepted = \(p: PendingAnswer\) => \{ if \(!hasLanded\(pendingId\)\) usePendingSends\.getState\(\)\.update\(sendAgent, pendingId, pendingFields\(p\)\); \};/);
  assert.match(box, /res = await onSend\(\{ text: messageText, attachments \}, \{ force, priorRowIds: rowsAtSend, clientSendId, onAccepted,/);
  assert.match(src('components/agent/Composer.tsx'), /\) => sendFromComposer\(agentId, payload, opts\);/);
  assert.match(src('components/AgentCard.tsx'), /return sendFromComposer\(agent\.id, payload, opts\);/);
});

// An accepted bubble is kind 'sent', which the idle backstop drops 20 s after a fresh read with the agent
// idle; the server may still be typing it, and nothing could bring it back. It is held like a send in flight.
test('the idle backstop keeps an accepted bubble (up to 2 min), drops it once answered', () => {
  const t0 = 5_000_000;
  const acc: PendingSend = { id: 'p1', agentId: 'a', display: 'Update', text: 'Update', createdAt: t0,
    ...pendingFields({ text: 'Update', kind: 'sent', tooltip: ACCEPTED_TIP, accepted: true }) } as PendingSend;
  const later = t0 + IDLE_BACKSTOP_MS + 10_000;
  assert.equal(afterIdle([acc], true, later).length, 1, 'still being typed: kept');
  assert.equal(afterIdle([acc], true, t0 + 2 * 60_000 + 1).length, 0, 'gives up with the send');
  const answered = { ...acc, tooltip: undefined, accepted: undefined };
  assert.equal(afterIdle([answered], true, later).length, 0, 'answered, unmatched, idle: the old backstop');
  const flagged = { ...acc, accepted: undefined, tooltip: 'still here', unconfirmed: true };
  assert.equal(afterIdle([flagged], true, later).length, 1, 'kept by the flag, whatever the tip says');
  const byCopy = { ...acc, accepted: undefined, tooltip: 'Not confirmed yet: leftover', unconfirmed: undefined };
  assert.equal(afterIdle([byCopy], true, later).length, 0, 'the tip words alone do not hold it');
});

test('wiring: a settled answer clears the accepted tip and hold (both settle branches)', () => {
  const box = src('components/chat/ChatInput.tsx');
  assert.match(box, /const SETTLED = \{ tooltip: undefined, accepted: undefined, unconfirmed: undefined \} as const;/);
  assert.equal(box.match(/\{ \.\.\.SETTLED, \.\.\.\(res\.pending \? pendingFields\(res\.pending\) : \{ kind: 'sent' \}\) \}/g)?.length, 2);
});

// An accepted bubble settled as unconfirmed after the 60 s wait was already 60 s old, so the next idle
// tick dropped it at once. Its answer starts its life as a sent bubble, as a "sending" bubble's does.
test('an accepted bubble answered starts the backstop count again', () => {
  const st = usePendingSends.getState();
  const old = Date.now() - 70_000;
  st.add({ id: 'acc-1', agentId: 'seat-a', display: 'Update', text: 'Update', kind: 'sent', tooltip: ACCEPTED_TIP, accepted: true,
    createdAt: old, sawBusy: true } as PendingSend);
  st.update('seat-a', 'acc-1', { tooltip: undefined, accepted: undefined, kind: 'sent' });
  const p = usePendingSends.getState().byAgent['seat-a']?.find((x) => x.id === 'acc-1');
  assert.ok(p, 'still there');
  assert.equal(p.accepted, undefined);
  assert.ok(p.createdAt > old + 60_000, 'counted from the answer');
  assert.equal(p.sawBusy, false);
  // a plain update of an unaccepted sent bubble keeps its age (unchanged behaviour)
  st.update('seat-a', 'acc-1', { tooltip: 'x' });
  assert.equal(usePendingSends.getState().byAgent['seat-a']?.find((x) => x.id === 'acc-1')?.createdAt, p.createdAt);
  st.remove('seat-a', 'acc-1');
});

// The transcript probe had no limit, so a stalled read could hold the send past the bubble's 2-min hold.
test('a stalled transcript probe gives up: the words stay, the send is not called Queued', async () => {
  assert.equal(PROBE_READ_MS, 15_000);
  globalThis.fetch = (async (url: string) => String(url).includes('/transcript') ? new Promise<Response>(() => {})
    : json({ state: 'unknown', reason: 'unverified_submit', sent_text: 'Update' }, 502)) as typeof fetch;
  mock.timers.enable({ apis: ['setTimeout', 'Date'], now: 1_000_000 });
  let done: Awaited<ReturnType<typeof sendFromComposer>> | undefined;
  void sendFromComposer('pm-demo', { text: 'Update', attachments: [] }, { force: false, clientSendId: ID }).then((r) => { done = r; });
  for (let s = 0; s < 400 && !done; s++) { await turn(); mock.timers.tick(100); await turn(); }
  assert.ok(done, 'settled within 40 s');
  assert.equal(done.ok, false);
  assert.equal(done.pending, undefined);
});
