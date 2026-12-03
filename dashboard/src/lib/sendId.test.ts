// r56 (gm msg_5b706e96, orchestraos-builder msg_7a6d71e8, avatar-dev msg_ee2b9064): the composer half of /send resend
// dedupe. One client_send_id per pending bubble, kept with its words through putBack: a resend of the unchanged restored
// words reuses it (the server replays its first answer instead of typing it twice: "Failed to fetch" though delivered,
// msg_47aecf8f); any edit, or a force retry, makes a new one. Same id with other words: the server's 409 send_id_reused
// sentence, the words kept, never "already answered".
import { test, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const src = (p: string) => readFileSync(new URL(p, import.meta.url), 'utf8');
const realFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = realFetch; });

type Reply = { status: number; body: unknown; headers?: Record<string, string> } | 'throw';
/** A fake server: every /send body it got, the answers in order (the last repeats), the transcript empty. */
function serve(...answers: Reply[]) {
  const bodies: Record<string, unknown>[] = [];
  let n = 0;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (String(url).includes('/transcript')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
    bodies.push(JSON.parse(String(init?.body ?? '{}')));
    const r = answers[Math.min(n++, answers.length - 1)];
    if (r === 'throw') throw new TypeError('Failed to fetch');
    return new Response(JSON.stringify(r.body), { status: r.status, headers: r.headers });
  }) as typeof fetch;
  return bodies;
}

test('ids: the server\'s shape (8-64 of [A-Za-z0-9_-]), a new one each time', async () => {
  const { newSendId, SEND_ID_RE } = await import('./sendId.ts');
  const a = newSendId(), b = newSendId();
  assert.match(a, /^[A-Za-z0-9_-]{8,64}$/);
  assert.match(b, SEND_ID_RE);
  assert.notEqual(a, b);
});

test('kept through putBack: the same words reuse the id; an edit, a file, a force retry or another agent get a new one', async () => {
  const { takeSendId, keepSendId, forgetSendId, sendKey } = await import('./sendId.ts');
  const k = sendKey('fix the build', []);
  const keep = (id: string) => keepSendId('pm-a', { id, key: k, box: 'fix the build' });
  const first = takeSendId('pm-a', k, false).id;
  keep(first);                                                    // nothing was sent (or nothing known): words back in the box
  assert.equal(takeSendId('pm-a', k, false).id, first, 'the unchanged words resend with the same id');
  keep(first);
  assert.notEqual(takeSendId('pm-a', sendKey('fix the build!', []), false).id, first, 'an edit is a new message');
  keep(first);
  assert.notEqual(takeSendId('pm-a', k, true).id, first, 'a force/overwrite retry is a new send');
  keep(first);
  assert.notEqual(takeSendId('pm-b', k, false).id, first, 'another agent never shares it');
  assert.notEqual(takeSendId('pm-a', sendKey('fix the build', [{ name: 'shot.png', size: 10 }]), false).id, first, 'a file added');
  keep(first);
  forgetSendId('pm-a', first);                                    // spent: forgotten
  assert.notEqual(takeSendId('pm-a', k, false).id, first);
});

test('one bubble per id: the resend takes it, so the same words sent again while it is out get a new one (review m1)', async () => {
  const { takeSendId, keepSendId, sendKey } = await import('./sendId.ts');
  const k = sendKey('yes', []);
  keepSendId('pm-m1', { id: 'r56-kept-0001', key: k, box: 'yes' });
  assert.equal(takeSendId('pm-m1', k, false).id, 'r56-kept-0001');
  assert.notEqual(takeSendId('pm-m1', k, false).id, 'r56-kept-0001', 'a deliberate repeat while the resend is out is a new message');
});

test('the kept id lives only while its words sit in the box as they came back (review M2: "yes" typed again later is new)', async () => {
  const { takeSendId, keepSendId, forgetIfEdited, sendKey } = await import('./sendId.ts');
  const k = sendKey('continue', []);
  keepSendId('pm-m2', { id: 'r56-kept-0002', key: k, box: 'continue' });
  forgetIfEdited('pm-m2', 'continue');                            // untouched: still kept
  assert.equal(takeSendId('pm-m2', k, false).id, 'r56-kept-0002');
  keepSendId('pm-m2', { id: 'r56-kept-0002', key: k, box: 'continue' });
  forgetIfEdited('pm-m2', '');                                    // cleared (the person saw it had landed)
  forgetIfEdited('pm-m2', 'continue');                            // and typed the same words again later
  assert.notEqual(takeSendId('pm-m2', k, false).id, 'r56-kept-0002');
});

test('the resend carries the rows its first send saw (review m2: its own row, landed since, is not an older one)', async () => {
  const { takeSendId, keepSendId, sendKey } = await import('./sendId.ts');
  const k = sendKey('go', []);
  const rows = new Set(['u1', 'u2']);
  keepSendId('pm-rows', { id: 'r56-kept-0003', key: k, box: 'go', priorRowIds: rows });
  assert.equal(takeSendId('pm-rows', k, false).priorRowIds, rows);
  assert.equal(takeSendId('pm-rows', k, false).priorRowIds, undefined, 'a new send takes the rows on screen now');
});

test('a resend of the same file carries the same upload_id: the server\'s key (words + upload ids) matches (review M1)', async () => {
  const { sendFromComposer } = await import('./agentSendFlow.ts');
  const bodies: Record<string, unknown>[] = []; let ups = 0;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (String(url).includes('/api/uploads')) return new Response(JSON.stringify({ filename: `up_${++ups}.png` }), { status: 200 });
    if (String(url).includes('/transcript')) return new Response(JSON.stringify({ items: [] }), { status: 200 });
    bodies.push(JSON.parse(String(init?.body ?? '{}')));
    if (bodies.length === 1) throw new TypeError('Failed to fetch');
    return new Response(JSON.stringify({ state: 'delivered', agent_state: 'idle', replayed: true }), { status: 200 });
  }) as typeof fetch;
  const shot = new File([new Uint8Array([1, 2, 3])], 'shot.png', { type: 'image/png' });
  const opts = { force: false, clientSendId: 'r56-withfile1' } as never;
  await sendFromComposer('pm-demo', { text: 'look at this', attachments: [shot] }, opts);
  await sendFromComposer('pm-demo', { text: 'look at this', attachments: [shot] }, opts);
  assert.equal(ups, 1, 'uploaded once');
  assert.deepEqual(bodies.map((b) => b.attachments), [[{ upload_id: 'up_1.png' }], [{ upload_id: 'up_1.png' }]]);
  // another file (another File) is its own upload
  await sendFromComposer('pm-demo', { text: 'look at this', attachments: [new File([new Uint8Array([1, 2, 3])], 'shot.png')] }, opts);
  assert.equal(ups, 2);
});

test('sendToAgent sends client_send_id in the JSON body (and nothing when there is none)', async () => {
  const { sendToAgent } = await import('./agentSend.ts');
  const bodies = serve({ status: 200, body: { state: 'delivered', agent_state: 'idle' } });
  await sendToAgent('pm-demo', { text: 'hi' }, { clientSendId: 'r56-abcdefgh' } as never);
  await sendToAgent('pm-demo', { text: 'hi' });
  assert.equal(bodies[0].client_send_id, 'r56-abcdefgh');
  assert.equal('client_send_id' in bodies[1], false);
});

test('the resend case: "Failed to fetch" though delivered, then the same words with the same id are answered as a replay', async () => {
  const { sendFromComposer } = await import('./agentSendFlow.ts');
  const first = { status: 200, body: { state: 'delivered', outcome: 'delivered-steer', agent_state: 'working', sent_text: 'fix the build', message_id: 'stq_1' } };
  const bodies = serve('throw', { ...first, body: { ...first.body, replayed: true }, headers: { 'X-Orchestra-Replayed': '1' } });
  const opts = { force: false, clientSendId: 'r56-sameid01' } as never;
  const a = await sendFromComposer('pm-demo', { text: 'fix the build', attachments: [] }, opts);
  assert.equal(a.ok, false, 'no answer: the words go back in the box');
  const b = await sendFromComposer('pm-demo', { text: 'fix the build', attachments: [] }, opts);
  assert.deepEqual(bodies.map((x) => x.client_send_id), ['r56-sameid01', 'r56-sameid01']);
  // a replay settles exactly as the first answer would have: one bubble, its chip, its note
  serve(first);
  const fresh = await sendFromComposer('pm-demo', { text: 'fix the build', attachments: [] }, { force: false } as never);
  assert.deepEqual(b, fresh);
});

test('same id, other words: the server\'s sentence, the words kept, the id dropped; never "already answered"', async () => {
  const { sendFromComposer } = await import('./agentSendFlow.ts');
  const ERR = 'This message id was already used for different words. Nothing was sent.';
  serve({ status: 409, body: { reason: 'send_id_reused', error: ERR } });
  const r = await sendFromComposer('pm-demo', { text: 'other words', attachments: [] }, { force: false, clientSendId: 'r56-sameid01' } as never);
  assert.equal(r.ok, false);
  assert.equal(r.refused, undefined, 'not the composer-hold overwrite');
  assert.equal(r.pending, undefined, 'no bubble');
  assert.equal(r.note, ERR);
  assert.equal((r as { forgetSendId?: boolean }).forgetSendId, true);
  assert.doesNotMatch(r.note || '', /already answered|delivered|replay/i);
});

