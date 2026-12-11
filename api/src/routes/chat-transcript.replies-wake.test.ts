/**
 * A turn that daemon mail opened is never read as the answer to a person (gm 12-06: the away card's Outcome quoted an
 * alarm-digest reply). Its line is hidden (lib/mailSenders.ts), and the opener must still say it was not a person.
 *
 * Run: npx tsx --test src/routes/chat-transcript.replies-wake.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync } from 'fs';
import { join } from 'path';
import Database from 'better-sqlite3';

const SEAT = 'zz-replies-wake-seat';                // never a real tmux session on any box
const G1 = '55555555-2222-4333-8444-000000000001';
const G2 = '55555555-2222-4333-8444-000000000002';
const ROT = '2026-12-02T20:00:00Z';

const root = testTmpDir('transcript-replies-wake-');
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
const mail = (from: string, subject: string) => `[MSG from ${from} | low] (sent 0m ago) ${subject} — Read /tmp/agent-msg-x.md and act on it.`;
const write = (sid: string, lines: string[]) => writeFileSync(join(projects, `${sid}.jsonl`), lines.join('\n') + '\n');
write(G1, []);
write(G2, [
  user('p1', 'draft the reply to the landlord', '2026-12-02T20:10:00Z'), said('p2', 'Draft: here it is.', '2026-12-02T20:10:05Z'),
  user('w1', mail('alarm-digest', 'alarm digest (last 24 h)'), '2026-12-02T20:20:00Z'),
  said('w2', 'Digest read: two alarms, both cleared.', '2026-12-02T20:20:05Z'),
  user('w3', mail('some-new-daemon', '[some-new-daemon] ok'), '2026-12-02T20:25:00Z'),
  said('w4', 'Noted.', '2026-12-02T20:25:05Z'),
  // His ask, then a Stop-hook line that continues the same turn: the reply after it is still the answer to him.
  user('q1', 'and the invoice?', '2026-12-02T20:30:00Z'), said('q2', 'Checking.', '2026-12-02T20:30:05Z'),
  user('k1', 'Stop hook feedback: Self-audit: your last turn ended without the answer.', '2026-12-02T20:30:10Z'),
  said('k2', 'Invoice sent: #1042.', '2026-12-02T20:30:20Z'),
]);
writeFileSync(join(orch, 'state', 'agents', `${SEAT}.json`), JSON.stringify({ session_id: G2, cwd: '/repo' }));
// A registry, so the allowlist applies: some-new-daemon is no seat.
writeFileSync(join(orch, 'registry.json'), JSON.stringify({ agents: { [SEAT]: {}, gm: {} } }));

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

test('a reply in a turn daemon mail opened is never a person-opened reply', async () => {
  const { status, body } = await get(`?since=${encodeURIComponent('2026-12-02T20:00:00Z')}`);
  assert.equal(status, 200);
  const by = Object.fromEntries(body.replies.map((r: any) => [r.text, r.opener]));
  assert.equal(by['Draft: here it is.'], 'person');
  assert.equal(by['Invoice sent: #1042.'], 'person', 'a hook line continues his turn; it is not a machine-opened turn');
  for (const t of ['Digest read: two alarms, both cleared.', 'Noted.']) {
    assert.ok(t in by, `${t} is still a row`);
    assert.notEqual(by[t], 'person', t);
    assert.ok(!['approval', 'decision', 'questionnaire', 'human_task'].includes(by[t]), t);
  }
});
