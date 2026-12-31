/**
 * GET /api/agents/:id/replies?since=: the replies a seat's chat drew for the operator since then, across a rotation,
 * through the secret redactor. The gateway's away card reads it (Shaw rule 2, 12-02).
 *
 * Run: npx tsx --test src/routes/chat-transcript.replies.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync } from 'fs';
import { join } from 'path';
import Database from 'better-sqlite3';

const SEAT = 'zz-replies-seat';                // never a real tmux session on any box
const G1 = '55555555-2222-4333-8444-000000000001';
const G2 = '55555555-2222-4333-8444-000000000002';
const ROT = '2026-12-02T20:00:00Z';

const root = testTmpDir('transcript-replies-');
const home = join(root, 'home');
const orch = join(root, 'orch');
const projects = join(home, '.claude', 'projects', '-repo');
mkdirSync(projects, { recursive: true });
mkdirSync(join(orch, 'state', 'agents'), { recursive: true });
process.env.HOME = home;
process.env.ORCHESTRA_DIR = orch;
if (!process.env.ORCHESTRA_CONFIG) {
  process.env.ORCHESTRA_CONFIG = join(new URL('../../..', import.meta.url).pathname, 'orchestra.example.toml');
}

{
  const db = new Database(join(orch, 'state', 'orchestra-registry.db'));
  db.exec(`CREATE TABLE lineages (root TEXT PRIMARY KEY, tier TEXT, runtime TEXT, reports_to TEXT,
             always_on INTEGER, purpose TEXT, machine TEXT, cwd TEXT);
           CREATE TABLE generations (id INTEGER PRIMARY KEY, root TEXT, generation INTEGER, session_id TEXT,
             conversation_path TEXT, model TEXT, spawned_at TEXT, spawned_by TEXT, promoted_at TEXT,
             promoted_by TEXT, retired_at TEXT, resume_command TEXT, note TEXT);
           CREATE TABLE canonical (root TEXT PRIMARY KEY, generation_id INTEGER, tmux_session TEXT, status TEXT);`);
  db.prepare('INSERT INTO lineages (root, cwd) VALUES (?, ?)').run(SEAT, '/repo');
  const g = db.prepare('INSERT INTO generations (id, root, generation, session_id, promoted_at, retired_at) VALUES (?,?,?,?,?,?)');
  g.run(1, SEAT, 1, G1, '2026-12-01T00:00:00Z', ROT);
  g.run(2, SEAT, 2, G2, ROT, null);
  db.prepare("INSERT INTO canonical VALUES (?, 2, ?, 'online')").run(SEAT, SEAT);
  db.close();
}

const user = (uuid: string, text: string, ts: string) =>
  JSON.stringify({ type: 'user', uuid, timestamp: ts, message: { role: 'user', content: text } });
const said = (uuid: string, text: string, ts: string) => JSON.stringify({
  type: 'assistant', uuid, timestamp: ts,
  message: { id: `m-${uuid}`, role: 'assistant', model: 'claude-opus-5-5', content: [{ type: 'text', text }] },
});
const tool = (uuid: string, ts: string) => JSON.stringify({
  type: 'assistant', uuid, timestamp: ts,
  message: { id: `m-${uuid}`, role: 'assistant', model: 'claude-opus-5-5',
    content: [{ type: 'tool_use', id: `t-${uuid}`, name: 'Bash', input: { command: 'ls' } }] },
});
const KEY = 'sk-ant-api03-' + 'B'.repeat(90);
const write = (sid: string, lines: string[]) => writeFileSync(join(projects, `${sid}.jsonl`), lines.join('\n') + '\n');
write(G1, [
  user('a1', 'what is the status?', '2026-12-02T18:00:00Z'), said('a2', 'Old answer, before he looked.', '2026-12-02T18:00:05Z'),
  user('b1', 'and the deploy?', '2026-12-02T19:30:00Z'), said('b2', 'Deployed: https://example.test/site', '2026-12-02T19:30:09Z'),
]);
write(G2, [
  user('c1', 'ship it', '2026-12-02T20:10:00Z'), said('c2', 'Checking CI first.', '2026-12-02T20:10:03Z'),
  tool('c3', '2026-12-02T20:10:04Z'), said('c4', `Shipped. The key was ${KEY}, now rotated.`, '2026-12-02T20:12:00Z'),
  // a turn agent mail opened: every line it said is a row in the chat, so each counts (gm msg_3107f8dc 12-03: every
  // reply the chat drew, mail and hook turns too; grok #818: the earlier lines are rows too); one turn, one answer
  user('d1', '[MSG from gm | high] (sent 0m ago) status? Read /tmp/x.md and act on it.', '2026-12-02T20:20:00Z'),
  said('d2', 'Working on the mail.', '2026-12-02T20:20:05Z'), tool('d3', '2026-12-02T20:20:06Z'),
  said('d4', 'Mail answered: the deploy is green.', '2026-12-02T20:20:30Z'),
  // a hook turn that said nothing: no row, no answer
  user('h1', '<task-notification><status>completed</status><summary>build</summary></task-notification>', '2026-12-02T20:25:00Z'),
  said('h2', '   ', '2026-12-02T20:25:01Z'), tool('h3', '2026-12-02T20:25:02Z'),
  // and he asks again after it
  user('e1', 'and now?', '2026-12-02T20:30:00Z'), said('e2', 'All done.', '2026-12-02T20:30:05Z'),
]);
writeFileSync(join(orch, 'state', 'agents', `${SEAT}.json`), JSON.stringify({ session_id: G2, cwd: '/repo' }));

const { default: router } = await import('./chat-transcript.js');

async function get(q: string): Promise<{ status: number; body: any }> {
  const express = (await import('express')).default;
  const a = express();
  a.use('/api/agents', router);
  const server = a.listen(0);
  try {
    const r = await fetch(`http://127.0.0.1:${(server.address() as any).port}/api/agents/${SEAT}/replies${q}`);
    return { status: r.status, body: await r.json() };
  } finally {
    server.close();
  }
}

test('replies since a time: across the rotation, oldest first, every line a mail turn said included', async () => {
  const { status, body } = await get(`?since=${encodeURIComponent('2026-12-02T19:00:00Z')}`);
  assert.equal(status, 200);
  assert.deepEqual(body.replies.map((r: any) => r.ts),
    ['2026-12-02T19:30:09Z', '2026-12-02T20:10:03Z', '2026-12-02T20:12:00Z', '2026-12-02T20:20:05Z', '2026-12-02T20:20:30Z',
     '2026-12-02T20:30:05Z']);
  assert.equal(body.count, 6);
  assert.equal(body.answers, 4, 'four turns drew a line (the mail turn once, the silent hook turn not at all)');
  assert.ok(body.replies.some((r: any) => r.text === 'Working on the mail.'), 'a mail turn\'s earlier line is a row too');
  assert.equal(body.replies[0].text, 'Deployed: https://example.test/site');
  assert.ok(!body.replies.some((r: any) => /ship it|Old answer/.test(r.text)), 'no user text, nothing before since');
});

test('each reply says its turn and what opened that turn, so a mail turn is never read as his answer', async () => {
  const { body } = await get(`?since=${encodeURIComponent('2026-12-02T19:00:00Z')}`);
  assert.deepEqual(body.replies.map((r: any) => [r.text.slice(0, 12), r.opener]), [
    ['Deployed: ht', 'person'], ['Checking CI ', 'person'], ['Shipped. The', 'person'],
    ['Working on t', 'relay'], ['Mail answere', 'relay'], ['All done.', 'person'],
  ]);
  const turns = body.replies.map((r: any) => r.turn);
  assert.equal(turns[1], turns[2], 'the ship-it turn drew two lines');
  assert.ok(turns[2] < turns[3] && turns[3] === turns[4] && turns[4] < turns[5], 'turns count up across the rotation');
});

test('a secret in a reply is redacted before it leaves', async () => {
  const { body } = await get(`?since=${encodeURIComponent('2026-12-02T20:11:00Z')}`);
  assert.equal(body.replies.length, 4);
  assert.match(body.replies[0].text, /^Shipped\. The key was /);
  assert.doesNotMatch(JSON.stringify(body), /sk-ant-api03-B{20}/);
});

test('since is required and must be a time with a zone', async () => {
  for (const q of ['', '?since=yesterday', `?since=${'x'.repeat(70)}`, '?since=2026-12-02T19:00:00']) {
    assert.equal((await get(q)).status, 400, q);
  }
});

test('the route keeps the newest REPLIES_ROUTE_MAX, plus the first answering turns, and the count keeps the total', async () => {
  const { REPLIES_ROUTE_MAX, REPLIES_FIRST_TURNS } = await import('./chat-transcript.js');
  const lines: string[] = [];
  for (let i = 0; i < REPLIES_ROUTE_MAX + 10; i++) {
    const t = new Date(Date.parse('2026-12-02T21:00:00Z') + i * 60_000).toISOString();
    lines.push(user(`m${i}`, `q${i}`, t), said(`r${i}`, `answer ${i}`, t));
  }
  write(G2, lines);
  const { body } = await get(`?since=${encodeURIComponent('2026-12-02T20:59:00Z')}`);
  assert.equal(body.count, REPLIES_ROUTE_MAX + 10);
  assert.equal(body.replies.length, REPLIES_ROUTE_MAX + REPLIES_FIRST_TURNS);
  assert.deepEqual(body.replies.slice(0, REPLIES_FIRST_TURNS + 1).map((r: any) => r.text),
    [...Array.from({ length: REPLIES_FIRST_TURNS }, (_, i) => `answer ${i}`), 'answer 10']);
  assert.equal(body.replies[body.replies.length - 1].text, `answer ${REPLIES_ROUTE_MAX + 9}`);
});

test('the answer to his ask survives more than REPLIES_ROUTE_MAX later mail replies (codex-gm on #879)', async () => {
  const { REPLIES_ROUTE_MAX } = await import('./chat-transcript.js');
  const at = (i: number) => new Date(Date.parse('2026-12-03T09:00:00Z') + i * 60_000).toISOString();
  const lines = [user('p0', 'draft the reply', at(0)), said('p1', 'Reading the thread.', at(0)), tool('p2', at(0)),
    said('p3', 'Draft: here it is.', at(1))];
  for (let i = 0; i < REPLIES_ROUTE_MAX + 10; i++) {
    lines.push(user(`x${i}`, `[MSG from gm | low] (sent 0m ago) alert ${i} — Read /tmp/agent-msg-x${i}.md and act on it.`, at(2 + i)),
      said(`y${i}`, `Alert ${i} handled.`, at(2 + i)));
  }
  write(G2, lines);
  const { body } = await get(`?since=${encodeURIComponent('2026-12-03T08:59:00Z')}`);
  assert.equal(body.count, REPLIES_ROUTE_MAX + 12);
  assert.equal(body.replies.length, REPLIES_ROUTE_MAX + 1, 'the newest, plus the closing reply of his turn only');
  assert.deepEqual([body.replies[0].text, body.replies[0].opener], ['Draft: here it is.', 'person']);
  assert.ok(body.replies.slice(1).every((r: any) => r.opener === 'relay'));
});

test("a seat's mail typed in mid-turn stays in his turn: his reply after it is his answer (gm msg_9ef8c753, #1004)", async () => {
  const queued = (uuid: string, text: string, ts: string) => JSON.stringify({ type: 'attachment', uuid, timestamp: ts,
    attachment: { type: 'queued_command', prompt: text, origin: { kind: 'human' }, commandMode: 'prompt' } });
  write(G2, [
    user('p0', 'can I ask any agent about any card?', '2026-12-04T09:00:00Z'), tool('p1', '2026-12-04T09:00:02Z'),
    queued('q2', '[MSG from gm | high] (sent 0m ago) re: chip order — Read /tmp/agent-msg-q2.md and act on it.', '2026-12-04T09:00:04Z'),
    tool('p3', '2026-12-04T09:00:06Z'), said('p4', 'Yes, and I have added that.', '2026-12-04T09:00:10Z'),
  ]);
  const { body } = await get(`?since=${encodeURIComponent('2026-12-04T08:59:00Z')}`);
  assert.deepEqual(body.replies.map((r: any) => [r.text, r.opener]), [['Yes, and I have added that.', 'person']]);
  assert.equal(body.answers, 1);
});
