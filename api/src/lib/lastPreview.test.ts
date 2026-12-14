/**
 * last_preview (avatar-dev msg_5d12d5c1): the newest line the chat draws, off the real chat assembly
 * (normalizeTranscript: audience, quiet-turn fold, wakes), plain text, cut. Plus the background cache
 * (services/last-preview.ts) that the list route and the status stream only read.
 *
 * Run: npx tsx --test src/lib/lastPreview.test.ts   (from api/)
 */
import { testTmpDir } from './testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, statSync, writeFileSync } from 'fs';
import { join } from 'path';

const dir = testTmpDir('last-preview-');
mkdirSync(join(dir, 'state'), { recursive: true });
process.env.ORCHESTRA_DIR = dir;
process.env.HOME = join(dir, 'home');
process.env.MSG_DB_PATH = join(dir, 'state', 'tasks.db');
if (!process.env.ORCHESTRA_CONFIG) {
  process.env.ORCHESTRA_CONFIG = join(new URL('../../..', import.meta.url).pathname, 'orchestra.example.toml');
}
writeFileSync(join(dir, 'registry.json'), JSON.stringify({ agents: { gm: {}, 'peer-dev': {} } }));
const { normalizeTranscript } = await import('../routes/chat-transcript.js');
const { lastPreviewOf, plainPreview, PREVIEW_CHARS } = await import('./lastPreview.js');
const { createPreviewCache, PATH_TTL_MS, PREVIEW_WINDOWS, WHOLE_MIN_MS, STITCH_MIN_MS, logKind } = await import('../services/last-preview.js');

const T = (s: number) => `2026-12-13T20:${String(10 + Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}.000Z`;
const user = (uuid: string, s: number, text: string) =>
  JSON.stringify({ type: 'user', uuid, timestamp: T(s), message: { role: 'user', content: text } });
const said = (uuid: string, s: number, text: string) => JSON.stringify({
  type: 'assistant', uuid, timestamp: T(s), message: { id: `m-${uuid}`, role: 'assistant', content: [{ type: 'text', text }] } });
const tool = (uuid: string, s: number) => JSON.stringify({
  type: 'assistant', uuid, timestamp: T(s),
  message: { id: `m-${uuid}`, role: 'assistant', content: [{ type: 'tool_use', id: `t-${uuid}`, name: 'Bash', input: { command: 'ls' } }] } });
const result = (uuid: string, s: number, of: string) => JSON.stringify({
  type: 'user', uuid, timestamp: T(s), message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: `t-${of}`, content: 'a.txt' }] } });
const mail = (from: string, subject: string) => `[MSG from ${from} | low] (sent 0m ago) ${subject} — Read /tmp/agent-msg-x.md and act on it.`;
const preview = (lines: string[]) => lastPreviewOf(normalizeTranscript(lines, 'gm', 'sid', 150, false, false).items);

test("the agent's reply to his message is the preview, from: agent, with its time", () => {
  assert.deepEqual(preview([user('p1', 0, 'is the build green?'), tool('p2', 1), result('p3', 2, 'p2'), said('p4', 3, 'Yes, **all 20** checks pass.')]),
    { text: 'Yes, all 20 checks pass.', at: T(3), from: 'agent' });
});

test('his own message is the preview until the agent answers, from: you', () => {
  assert.deepEqual(preview([user('p1', 0, 'is the build green?'), said('p2', 3, 'Yes.'), user('p3', 9, 'ship it')]),
    { text: 'ship it', at: T(9), from: 'you' });
});

test('machine mail and a quiet machine turn never become the preview: the last conversation line stays', () => {
  const lines = [user('p1', 0, 'is the build green?'), said('p2', 3, 'Yes.'),
    user('m1', 10, mail('cpu-guard', 'cpu-guard reniced your job to 19')), said('m2', 11, 'Noted.\n\n⤷ quiet'),
    user('m3', 20, mail('lineage-daemon', '[WAL DELTA] hydrate from orchestraos-builder blue')), tool('m4', 21), said('m5', 22, '⤷ quiet')];
  assert.deepEqual(preview(lines), { text: 'Yes.', at: T(3), from: 'agent' });
});

test('a reply to machine mail that carries news (no quiet marker) is drawn, so it is the preview', () => {
  const lines = [user('p1', 0, 'hi'), said('p2', 1, 'Hi.'),
    user('m1', 10, mail('disk-guard', '[disk-guard] root 95% used')), said('m2', 11, 'The VPS disk is 95% full.')];
  assert.equal(preview(lines)?.text, 'The VPS disk is 95% full.');
});

test('the "⤷ continuing" line is removed; a reply that was only a marker is skipped', () => {
  assert.equal(preview([user('p1', 0, 'fix it'), said('p2', 1, 'On it: rebuilding the API.\n\n⤷ continuing')])?.text,
    'On it: rebuilding the API.');
  assert.deepEqual(preview([user('p1', 0, 'fix it'), said('p2', 1, '⤷ continuing')]), { text: 'fix it', at: T(0), from: 'you' });
});

test('a Stop-hook line, a slash command and a task notification are not his words', () => {
  const base = [user('p1', 0, 'hi'), said('p2', 1, 'Hi.')];
  assert.equal(preview([...base, user('h1', 5, 'Stop hook feedback: continue')])?.text, 'Hi.');
  assert.equal(preview([...base, user('c1', 5, '<command-name>/compact</command-name>')])?.text, 'Hi.');
  assert.equal(preview([...base, user('n1', 5, '<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n</task-notification>')])?.text, 'Hi.');
});

test('a seat-mail turn: neither the mail nor its quiet reply is the preview; an empty chat is null', () => {
  const seat = [user('s1', 5, mail('peer-dev', 'please look at the build')), said('s2', 6, 'Looked: green.\n\n⤷ quiet')];
  assert.equal(preview([user('p1', 0, 'hi'), said('p2', 1, 'Hi.'), ...seat])?.text, 'Hi.');
  assert.equal(preview([]), null);
});

test('a log with no turn of his: the chat draws the newest reply (iOS 334), so the preview does too', () => {
  const seat = [user('s1', 5, mail('peer-dev', 'please look at the build')), said('s2', 6, 'Looked: green.\n\n⤷ quiet')];
  assert.equal(preview(seat)?.text, 'Looked: green.');
});

test('plainPreview: attachment lines as names, markdown reduced, whitespace collapsed', () => {
  assert.equal(plainPreview('see this\n[attached: "Quarterly plan (draft 2).png" /x/1797_ab.png (png, 74 B)]'), 'see this Quarterly plan (draft 2).png');
  assert.equal(plainPreview('[IMAGE: /home/u/.orchestra/state/uploads/1797_ab.png]'), '1797_ab.png');
  assert.equal(plainPreview('## Done\n\n- **#912** live\n- see [the PR](https://x/912) and `api/x.ts`\n\n```ts\nconst a = 1;\n```'),
    'Done #912 live see the PR and api/x.ts const a = 1;');
  assert.equal(plainPreview('snake_case_name and *one* _two_'), 'snake_case_name and one two');
});

test('plainPreview: at most PREVIEW_CHARS, cut at a word', () => {
  const out = plainPreview('word '.repeat(100));
  assert.ok(out.length <= PREVIEW_CHARS && out.endsWith('word'), out);
  assert.equal(plainPreview('x'.repeat(400)).length, PREVIEW_CHARS);
});

// ---------------------------------------------------------------- the cache

function fakeDeps() {
  const files = new Map<string, { sig: string; items: any[]; kind?: 'tail' | 'whole' | 'too-big' }>();
  const calls = { resolve: 0, items: 0, stitched: 0, limits: [] as number[] };
  const stitched = new Map<string, any[]>();
  let clock = 1_000_000;
  const scheduled: { fn: () => void; ms: number }[] = [];
  const deps = {
    resolve: (id: string) => { calls.resolve++; return files.has(`/log/${id}`) ? { path: `/log/${id}`, sid: 's' } : { path: null, sid: null }; },
    sig: (p: string) => files.get(p)?.sig ?? null,
    kind: (p: string) => files.get(p)?.kind ?? 'tail',
    items: (p: string, _id: string, _sid: string | null, limit: number) => { calls.items++; calls.limits.push(limit); return files.get(p)!.items.slice(-limit); },
    stitched: (id: string) => { calls.stitched++; return stitched.get(id) ?? []; },
    now: () => clock,
    later: (fn: () => void, ms: number) => { scheduled.push({ fn, ms }); },
  };
  const reply = (text: string) => [{ kind: 'text', role: 'assistant', audience: 'user', text, ts: T(1) }];
  return { files, calls, deps, reply, stitched, scheduled, tick: (ms: number) => { clock += ms; } };
}

test('the cache reads a chat only when its file moved; get() never reads', async () => {
  const f = fakeDeps();
  const cache = createPreviewCache(f.deps);
  f.files.set('/log/a', { sig: '1', items: f.reply('first') });
  assert.equal(cache.get('a'), null);
  await cache.refresh(['a']);
  assert.equal(cache.get('a')?.text, 'first');
  await cache.refresh(['a']);
  assert.equal(f.calls.items, 1, 'same size+mtime: not read again');
  f.files.set('/log/a', { sig: '2', items: f.reply('second') });
  await cache.refresh(['a']);
  assert.equal(cache.get('a')?.text, 'second');
  assert.equal(f.calls.resolve, 1, 'the path is resolved once per PATH_TTL_MS');
  f.tick(PATH_TTL_MS);
  await cache.refresh(['a']);
  assert.equal(f.calls.resolve, 2);
});

test('the cache: a seat with no chat, or whose file went, reads null; a throwing seat keeps its last value', async () => {
  const f = fakeDeps();
  const cache = createPreviewCache(f.deps);
  await cache.refresh(['none']);
  assert.equal(cache.get('none'), null);
  f.files.set('/log/b', { sig: '1', items: f.reply('kept') });
  await cache.refresh(['b']);
  f.files.set('/log/b', { sig: '2', items: null as any });
  await cache.refresh(['b']);
  assert.equal(cache.get('b')?.text, 'kept');
  f.files.delete('/log/b');
  await cache.refresh(['b']);
  assert.equal(cache.get('b'), null);
});

test('refreshes run one at a time: a call during a pass joins it', async () => {
  const f = fakeDeps();
  const cache = createPreviewCache(f.deps);
  for (const id of ['a', 'b', 'c']) f.files.set(`/log/${id}`, { sig: '1', items: f.reply(id) });
  const p1 = cache.refresh(['a']);
  const p2 = cache.refresh(['b', 'c']);
  assert.equal(p1, p2);
  await p2;
  assert.deepEqual(['a', 'b', 'c'].map((id) => cache.get(id)?.text), ['a', 'b', 'c']);
});

test('a busy seat whose tail is all work: the window widens until a line qualifies', async () => {
  const f = fakeDeps();
  const cache = createPreviewCache(f.deps);
  const work = Array.from({ length: PREVIEW_WINDOWS[0] + 5 }, () => ({ kind: 'tool_use', role: 'assistant', audience: 'agent' }));
  f.files.set('/log/busy', { sig: '1', items: [...f.reply('the last thing said'), ...work] });
  await cache.refresh(['busy']);
  assert.equal(cache.get('busy')?.text, 'the last thing said');
  assert.deepEqual(f.calls.limits, [PREVIEW_WINDOWS[0], PREVIEW_WINDOWS[1]]);
  assert.equal(f.calls.stitched, 0);
});

test('a log that can only be parsed whole and is too big: no preview, and no read at all (nor the stitch)', async () => {
  const f = fakeDeps();
  const cache = createPreviewCache(f.deps);
  f.files.set('/log/big', { sig: '1', items: f.reply('said in a huge grok log'), kind: 'too-big' });
  await cache.refresh(['big']);
  assert.equal(cache.get('big'), null);
  assert.equal(f.calls.items + f.calls.stitched, 0);
  f.files.set('/log/big', { sig: '2', items: f.reply('now small again'), kind: 'tail' });
  await cache.refresh(['big']);
  assert.equal(cache.get('big')?.text, 'now small again');
});

test('a whole-parse log under the cap is re-read at most every WHOLE_MIN_MS; its change is picked up after', async () => {
  const f = fakeDeps();
  const cache = createPreviewCache(f.deps);
  f.files.set('/log/g', { sig: '1', items: f.reply('one'), kind: 'whole' });
  await cache.refresh(['g']);
  f.files.set('/log/g', { sig: '2', items: f.reply('two'), kind: 'whole' });
  f.tick(WHOLE_MIN_MS - 1);
  await cache.refresh(['g']);
  assert.equal(cache.get('g')?.text, 'one', 'throttled: the last value stands');
  assert.equal(f.calls.items, 1, 'and nothing was read');
  assert.deepEqual(f.scheduled.map((x) => x.ms), [1], 'a retry is scheduled for when the window opens');
  f.tick(1);
  f.scheduled.shift()!.fn();                         // nothing else asks: the retry alone brings the change in
  await cache.refresh([]);
  assert.equal(cache.get('g')?.text, 'two', 'the change is read once the window passes');
});

test('a whole-parse seat with no line is never stitched (its earlier generations are whole-parse too)', async () => {
  const f = fakeDeps();
  const cache = createPreviewCache(f.deps);
  f.files.set('/log/g', { sig: '1', items: [{ kind: 'tool_use', role: 'assistant', audience: 'agent' }], kind: 'whole' });
  f.stitched.set('g', f.reply('an old generation'));
  await cache.refresh(['g']);
  assert.equal(cache.get('g'), null);
  assert.equal(f.calls.stitched, 0);
});

test('the stitched fallback runs at most every STITCH_MIN_MS per seat', async () => {
  const f = fakeDeps();
  const cache = createPreviewCache(f.deps);
  const work = [{ kind: 'tool_use', role: 'assistant', audience: 'agent' }];
  f.files.set('/log/rot', { sig: '1', items: work });
  f.stitched.set('rot', f.reply('before'));
  await cache.refresh(['rot']);
  f.files.set('/log/rot', { sig: '2', items: [...work, ...work] });
  f.stitched.set('rot', f.reply('after'));
  f.tick(STITCH_MIN_MS - 1);
  await cache.refresh(['rot']);
  assert.equal(f.calls.stitched, 1, 'no second stitch inside the window');
  assert.equal(cache.get('rot')?.text, 'before');
  assert.deepEqual(f.scheduled.map((x) => x.ms), [1]);
  f.tick(1);
  f.scheduled.shift()!.fn();
  await cache.refresh([]);
  assert.equal(f.calls.stitched, 2);
  assert.equal(cache.get('rot')?.text, 'after');
});

test('a fresh generation with no line yet: the stitched chat (previous generation) gives the preview', async () => {
  const f = fakeDeps();
  const cache = createPreviewCache(f.deps);
  f.files.set('/log/rot', { sig: '1', items: [{ kind: 'tool_use', role: 'assistant', audience: 'agent' }] });
  f.stitched.set('rot', f.reply('said before the rotation'));
  await cache.refresh(['rot']);
  assert.equal(cache.get('rot')?.text, 'said before the rotation');
  assert.deepEqual(f.calls.limits, [PREVIEW_WINDOWS[0]], 'a short generation is read once, then the stitch');
});

test("the spawn boot line is not his words (the chat hides it)", () => {
  assert.equal(preview([user('b1', 0, 'You are gm-g9. Read /tmp/agent-init-gm-g9.md and follow all instructions in it.')]), null);
  assert.equal(preview([user('p1', 0, 'hi'), said('p2', 1, 'Hi.'), user('b1', 5, 'You are gm-g9. Read /tmp/agent-init-gm-g9.md and follow it.')])?.text, 'Hi.');
});

test('a fleet-mail nudge typed into the pane and a raw JSON reply are never the preview', () => {
  const base = [user('p1', 0, 'hi'), said('p2', 1, 'Hi.')];
  assert.equal(preview([...base, user('f1', 5, '[fleet-mail] 1 pending message for gm in msg_store. Read: python3 msg_store.py inbox')])?.text, 'Hi.');
  assert.equal(preview([...base, said('j1', 6, '{"facts": ["a", "b"]}')])?.text, 'Hi.');
});

test('logKind: a whole-parse grammar (grok, codex) is whole up to the cap, too-big past it; a Claude log is tail at any size', () => {
  const dir = testTmpDir('preview-big-');
  {
    const grok = JSON.stringify({ method: 'session/update', params: { update: { sessionUpdate: 'agent_message_chunk' } } });
    const codex = JSON.stringify({ timestamp: '2026-12-14T00:00:00Z', ordinal: 0, type: 'session_meta', payload: { id: 'x' } });
    const claude = JSON.stringify({ type: 'user', uuid: 'u1', message: { role: 'user', content: 'hi' } });
    const write = (name: string, line: string) => { const p = join(dir, name); writeFileSync(p, (line + '\n').repeat(40)); return p; };
    const g = write('updates.jsonl', grok), c = write('rollout-x.jsonl', codex), k = write('k.jsonl', claude);
    const size = statSync(g).size;
    assert.equal(logKind(g, size - 1), 'too-big', 'grok over the cap');
    assert.equal(logKind(g, size), 'whole', 'grok at the cap');
    assert.equal(logKind(c, statSync(c).size - 1), 'too-big', 'codex over the cap');
    assert.equal(logKind(k, 1), 'tail', 'a Claude log is read from its tail at any size');
    assert.equal(logKind(join(dir, 'missing.jsonl'), 1), 'tail');
  }
});
