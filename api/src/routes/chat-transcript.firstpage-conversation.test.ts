/**
 * The first page is sized by conversation, not raw items (gm msg_cbb8a68a, Shaw 2026-12-02 10:32 Tulum: "I haven't
 * seen ANYTHING since" 23:49). On a tool-heavy seat 40 raw items were ~25 minutes of tool calls, so every reply
 * before that sat behind "load older", which the client never asked for. The first page now reads on until it holds
 * the last FIRST_PAGE_OPENERS person messages (or FIRST_PAGE_CAP raw items, or the start of the chat).
 *
 * Run: npx tsx --test src/routes/chat-transcript.firstpage-conversation.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync, appendFileSync } from 'fs';
import { join } from 'path';
import Database from 'better-sqlite3';

const SEAT = 'zz-firstpage-convo-seat';              // never a real tmux session on any box
const SID = '44444444-2222-4333-8444-0000000000c1';

const root = testTmpDir('transcript-firstpage-convo-');
const home = join(root, 'home');
const orch = join(root, 'orch');
const projects = join(home, '.claude', 'projects', '-repo');
mkdirSync(projects, { recursive: true });
mkdirSync(join(orch, 'state', 'agents'), { recursive: true });
process.env.HOME = home;
process.env.ORCHESTRA_DIR = orch;
process.env.MSG_DB_PATH = join(orch, 'state', 'tasks.db');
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
  db.prepare('INSERT INTO generations (id, root, generation, session_id, promoted_at) VALUES (1, ?, 1, ?, ?)').run(SEAT, SID, '2026-10-20T00:00:00Z');
  db.prepare("INSERT INTO canonical VALUES (?, 1, ?, 'online')").run(SEAT, SEAT);
  db.close();
}
{
  // The message store the queued merge reads (tests/queued-merge.test.ts has the same shape).
  const db = new Database(process.env.MSG_DB_PATH);
  db.exec(`CREATE TABLE messages (
    id TEXT PRIMARY KEY, conversation_id TEXT, task_id TEXT, parent_id TEXT,
    type TEXT NOT NULL, from_agent TEXT NOT NULL, to_agent TEXT NOT NULL,
    subject TEXT, body TEXT, priority TEXT DEFAULT 'medium', source TEXT,
    status TEXT NOT NULL DEFAULT 'pending', retry_count INTEGER DEFAULT 0,
    max_retries INTEGER DEFAULT 5, metadata TEXT, depends_on TEXT,
    gather_mode TEXT, tenant_id TEXT DEFAULT 'operator',
    created_at TEXT NOT NULL, attempted_at TEXT, delivered_at TEXT,
    acknowledged_at TEXT, archived_at TEXT, error TEXT);`);
  db.close();
}

const ts = (i: number) => new Date(Date.UTC(2026, 11, 2, 0, 0, 0) + i * 1000).toISOString();
const user = (i: number) => JSON.stringify({ type: 'user', uuid: `u${i}`, timestamp: ts(i), message: { role: 'user', content: `question ${i}` } });
const reply = (i: number) => JSON.stringify({
  type: 'assistant', uuid: `a${i}`, timestamp: ts(i),
  message: { role: 'assistant', content: [{ type: 'text', text: `answer ${i}` }] },
});
const call = (i: number) => JSON.stringify({
  type: 'assistant', uuid: `c${i}`, timestamp: ts(i),
  message: { role: 'assistant', content: [{ type: 'tool_use', id: `t${i}`, name: 'Bash', input: { command: `echo ${i}` } }] },
});
const result = (i: number) => JSON.stringify({
  type: 'user', uuid: `r${i}`, timestamp: ts(i),
  message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: `t${i}`, content: `${i}` }] },
});
// Shaw's question, the answer, then 400 tool items, then his next question and its answer, then 60 more tool items.
const lines: string[] = [user(0), reply(1)];
for (let i = 2; i < 402; i += 2) lines.push(call(i), result(i + 1));
lines.push(user(500), reply(501));
for (let i = 502; i < 562; i += 2) lines.push(call(i), result(i + 1));
writeFileSync(join(projects, `${SID}.jsonl`), lines.join('\n') + '\n');
writeFileSync(join(orch, 'state', 'agents', `${SEAT}.json`), JSON.stringify({ session_id: SID, cwd: '/repo' }));

const { default: router, FIRST_PAGE_LIMIT } = await import('./chat-transcript.js');
const { clearFirstPageCache } = await import('../services/transcript-first-page-cache.js');

async function first(q = ''): Promise<any> {
  const express = (await import('express')).default;
  const a = express();
  a.use('/api/agents', router);
  const server = a.listen(0);
  try {
    const r = await fetch(`http://127.0.0.1:${(server.address() as any).port}/api/agents/${SEAT}/transcript${q}`);
    return await r.json();
  } finally {
    server.closeAllConnections();
    server.close();
  }
}

test('400 tool items between two of the person\'s messages: both, and both answers, are on the first page', async () => {
  clearFirstPageCache();
  const env = await first();
  const ids = env.items.map((it: any) => it.uuid);
  for (const want of ['u0', 'a1', 'u500', 'a501']) assert.ok(ids.includes(want), `${want} is on the first page (got ${ids.length} items)`);
  assert.ok(env.items.length > FIRST_PAGE_LIMIT);
  assert.equal(env.has_older, false, 'the window reached the start of the chat');
});

test('an explicit ?limit= is still a raw-item limit', async () => {
  clearFirstPageCache();
  const env = await first('?limit=40');
  assert.equal(env.items.length, 40);
  assert.equal(env.has_older, true);
});
