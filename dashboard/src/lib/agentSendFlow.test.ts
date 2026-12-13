// The composer's send, end to end against a fake server: what the box does for each answer.
import { test, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { sendFromComposer } from './agentSendFlow.ts';

const realFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = realFetch; });

type Reply = { status: number; body: unknown } | 'throw';
function serve(send: Reply, transcript: Reply = { status: 200, body: { items: [] } }) {
  const calls: string[] = [];
  globalThis.fetch = (async (url: string) => {
    calls.push(String(url));
    const r = String(url).includes('/transcript') ? transcript : send;
    if (r === 'throw') throw new TypeError('Failed to fetch');
    return new Response(JSON.stringify(r.body), { status: r.status });
  }) as typeof fetch;
  return calls;
}
const go = (prior?: Set<string>) => sendFromComposer('pm-demo', { text: 'hello there', attachments: [] }, { force: false, priorRowIds: prior });

test('delivered to an idle agent: ok, and a plain pending bubble with the text the agent got', async () => {
  serve({ status: 200, body: { state: 'delivered', agent_state: 'idle', sent_text: 'hello there' } });
  const r = await go();
  assert.equal(r.ok, true);
  assert.deepEqual(r.pending, { text: 'hello there', kind: 'sent', pointer: undefined });
});

test('delivered mid-turn: the bubble gets the queued chip and the note says it waits for the turn', async () => {
  serve({ status: 200, body: { state: 'delivered', agent_state: 'working', sent_text: 'hello there' } });
  const r = await go();
  assert.equal(r.pending?.kind, 'queuedInTurn');
  assert.match(r.note || '', /turn ends/);
});

test('held: not "ok" (no sent tick), but it leaves the box as an amber held bubble', async () => {
  serve({ status: 200, body: { state: 'held', reason: 'busy_working', sent_text: 'hello there' } });
  const r = await go();
  assert.equal(r.ok, false);
  assert.equal(r.held, true);
  assert.equal(r.pending?.kind, 'held');
});

test('composer hold (409): refused, the text stays, no bubble', async () => {
  serve({ status: 409, body: { busy: true, composer_text: 'draft', payload: { text: 'hello there' } } });
  const r = await go();
  assert.equal(r.refused, true);
  assert.equal(r.pending, undefined);
  assert.equal(r.forgetSendId, undefined, 'a refusal keeps its id for the retry');
});

test('unknown + the transcript has it (a NEW row): treated as delivered', async () => {
  serve({ status: 502, body: { state: 'unknown', reason: 'unverified_submit', sent_text: 'hello there' } },
    { status: 200, body: { items: [{ kind: 'text', role: 'user', uuid: 'u9', text: 'hello there' }] } });
  const r = await go(new Set(['u1']));
  assert.equal(r.ok, true);
  assert.equal(r.pending?.kind, 'sent');
});

test('unknown + only an OLDER identical row: not evidence -> could not confirm, text kept', async () => {
  serve({ status: 502, body: { state: 'unknown', reason: 'unverified_submit' } },
    { status: 200, body: { items: [{ kind: 'text', role: 'user', uuid: 'u1', text: 'hello there' }] } });
  const r = await go(new Set(['u1']));
  assert.equal(r.ok, false);
  assert.equal(r.pending, undefined);
  assert.equal(r.forgetSendId, undefined, 'an unknown answer keeps its id');
  assert.match(r.note || '', /couldn.t confirm/i);
});

test('unknown + the transcript cannot be read: could not confirm, never "not sent"', async () => {
  serve({ status: 502, body: { state: 'unknown', reason: 'unverified_submit' } }, { status: 500, body: {} });
  const r = await go();
  assert.equal(r.ok, false);
  assert.match(r.note || '', /couldn.t confirm/i);
  assert.doesNotMatch(r.note || '', /not sent/i);
});

test('the connection drops mid-request but the transcript shows it: delivered', async () => {
  let n = 0;
  globalThis.fetch = (async (url: string) => {
    if (String(url).includes('/transcript')) return new Response(JSON.stringify({ items: [{ kind: 'text', role: 'user', uuid: 'u5', text: 'hello there' }] }));
    n += 1; throw new TypeError('Failed to fetch');
  }) as typeof fetch;
  const r = await go(new Set());
  assert.equal(n, 1);
  assert.equal(r.ok, true);
});

test('a definite server failure (durable write failed): not delivered, no bubble, the id is not kept', async () => {
  serve({ status: 502, body: { state: 'held', reason: 'durable_write_failed', error: 'Could not store the message — it was not delivered.' } });
  const r = await go();
  assert.equal(r.ok, false);
  assert.equal(r.pending, undefined);
  assert.equal(r.forgetSendId, true, 'Send again must not replay this failure');
  assert.match(r.note || '', /not delivered/);
});

test('an attached file goes to the agent with its original name, the stored file keeps the server name (Shaw 12-13)', async () => {
  const bodies: unknown[] = [];
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (String(url) === '/api/uploads') {
      return new Response(JSON.stringify({ path: '/d/state/uploads/1797194500_nokymx.zip', filename: '1797194500_nokymx.zip',
        originalname: 'call-transcripts-dec8-11.zip', size: 105881 }));
    }
    if (init?.body && typeof init.body === 'string') bodies.push(JSON.parse(init.body));
    return new Response(JSON.stringify({ state: 'delivered', agent_state: 'idle', sent_text: 'x' }));
  }) as typeof fetch;
  const file = new File(['zip'], 'call-transcripts-dec8-11.zip', { type: 'application/zip' });
  await sendFromComposer('pm-demo', { text: 'the transcripts', attachments: [file] }, { force: false });
  const send = bodies.find((b) => (b as { attachments?: unknown }).attachments) as { attachments: unknown[] };
  assert.deepEqual(send.attachments, [{ upload_id: '1797194500_nokymx.zip', name: 'call-transcripts-dec8-11.zip' }]);
});
