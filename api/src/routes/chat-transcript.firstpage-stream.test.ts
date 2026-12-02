/**
 * The chat stream's snapshot replaces the poll's first page on connect, so both are sized by conversation and must be
 * the same items (PR #796). Here the stop falls INSIDE the earlier generation's log (the current one holds 3 person
 * messages, the page wants 10), by the opener count and by the item cap: the tailer's hand-off to the earlier
 * generations (sizedTail's `short`, then stitchedOlder from the cursor) must land where the poll's window does.
 * Also: ?raw=1 keeps the raw newest `limit` for a reader that is not a chat screen.
 *
 * Run: npx tsx --test src/routes/chat-transcript.firstpage-stream.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync } from 'fs';
import { join } from 'path';
import Database from 'better-sqlite3';

const SEAT = 'zz-firstpage-stream-seat';            // never a real tmux session on any box
const G1 = '44444444-2222-4333-8444-0000000000d1';
const G2 = '44444444-2222-4333-8444-0000000000d2';
const T12 = '2026-12-01T12:00:00Z';                 // G2 took over from G1

const root = testTmpDir('transcript-firstpage-stream-');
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
  const g = db.prepare('INSERT INTO generations (id, root, generation, session_id, promoted_at, retired_at) VALUES (?,?,?,?,?,?)');
  g.run(1, SEAT, 1, G1, '2026-12-01T00:00:00Z', T12);
  g.run(2, SEAT, 2, G2, T12, null);
  db.prepare("INSERT INTO canonical VALUES (?, 2, ?, 'online')").run(SEAT, SEAT);
  db.close();
}
{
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

// One item per log line, so neither lane has a line to keep whole at its edge.
const ts = (base: string, i: number) => new Date(Date.parse(base) + i * 1000).toISOString();
const user = (id: string, at: string) => JSON.stringify({ type: 'user', uuid: id, timestamp: at, message: { role: 'user', content: `question ${id}` } });
const reply = (id: string, at: string) => JSON.stringify({
  type: 'assistant', uuid: id, timestamp: at, message: { id: `m-${id}`, role: 'assistant', content: [{ type: 'text', text: `answer ${id}` }] },
});
const call = (id: string, at: string) => JSON.stringify({
  type: 'assistant', uuid: id, timestamp: at, message: { id: `m-${id}`, role: 'assistant', content: [{ type: 'tool_use', id: `t-${id}`, name: 'Bash', input: { command: `echo ${id}` } }] },
});
const result = (id: string, of: string, at: string) => JSON.stringify({
  type: 'user', uuid: id, timestamp: at, message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: `t-${of}`, content: 'ok' }] },
});
/** `turns` exchanges: a question, its answer, then `tools` call/result pairs. */
function log(prefix: string, base: string, turns: number, tools: number): string[] {
  const out: string[] = [];
  let n = 0;
  for (let t = 0; t < turns; t++) {
    out.push(user(`${prefix}u${t}`, ts(base, n++)), reply(`${prefix}a${t}`, ts(base, n++)));
    for (let k = 0; k < tools; k++) out.push(call(`${prefix}c${t}-${k}`, ts(base, n++)), result(`${prefix}r${t}-${k}`, `${prefix}c${t}-${k}`, ts(base, n++)));
  }
  return out;
}
// The earlier generation: 15 exchanges of 4 tool pairs; the current one: 3 exchanges of 20 tool pairs (126 items).
writeFileSync(join(projects, `${G1}.jsonl`), log('g1', '2026-12-01T01:00:00Z', 15, 4).join('\n') + '\n');
writeFileSync(join(projects, `${G2}.jsonl`), log('g2', '2026-12-01T13:00:00Z', 3, 20).join('\n') + '\n');
writeFileSync(join(orch, 'state', 'agents', `${SEAT}.json`), JSON.stringify({ session_id: G2, cwd: '/repo' }));

const { default: router, firstPageSizingForTests } = await import('./chat-transcript.js');
const { clearFirstPageCache } = await import('../services/transcript-first-page-cache.js');
const { TranscriptTailer } = await import('../services/transcript-tail.js');

async function poll(q = ''): Promise<any> {
  const express = (await import('express')).default;
  const a = express();
  a.use('/api/agents', router);
  const server = a.listen(0);
  try {
    return await (await fetch(`http://127.0.0.1:${(server.address() as any).port}/api/agents/${SEAT}/transcript${q}`)).json();
  } finally {
    server.closeAllConnections();
    server.close();
  }
}
function snapshot(limit: number): any {
  const t = new TranscriptTailer({
    agentId: SEAT, resolve: () => ({ path: join(projects, `${G2}.jsonl`), sid: G2 }), limit,
    interrupted: { read: () => [], sig: () => '' }, windowGone: () => false, sized: true,
  });
  const got: any[] = [];
  const off = t.subscribe((e) => got.push(e), undefined, limit);
  off();
  return got[0];
}
const persons = (items: any[]) => items.filter((it: any) => it.kind === 'text' && it.role === 'user' && /^g\du\d+$/.test(it.uuid ?? '')).map((it: any) => it.uuid);

test('stopped by the opener count inside the earlier generation: stream and poll are the same items', async () => {
  for (const limit of [40, 150]) {
    clearFirstPageCache();
    const page = await poll(`?limit=${limit}`);
    assert.deepEqual(persons(page.items), ['g1u8', 'g1u9', 'g1u10', 'g1u11', 'g1u12', 'g1u13', 'g1u14', 'g2u0', 'g2u1', 'g2u2'],
      `limit ${limit}: the last 10 person messages, 7 of them in the earlier generation`);
    assert.equal(page.has_older, true);
    const snap = snapshot(limit);
    assert.deepEqual(snap.items.map((i: any) => JSON.stringify(i)), page.items.map((i: any) => JSON.stringify(i)), `limit ${limit}`);
  }
});

test('stopped by the item cap inside the earlier generation: stream and poll are the same items', async () => {
  try {
    firstPageSizingForTests({ cap: 150 });
    clearFirstPageCache();
    const page = await poll('?limit=40');
    assert.equal(page.items.filter((it: any) => it.kind !== 'rotation').length, 150, 'the cap, log items only');
    assert.ok(persons(page.items).includes('g1u14') && !persons(page.items).includes('g1u8'), 'it stopped inside the earlier generation');
    const snap = snapshot(40);
    assert.deepEqual(snap.items.map((i: any) => JSON.stringify(i)), page.items.map((i: any) => JSON.stringify(i)));
  } finally {
    firstPageSizingForTests(null);
  }
});

test('?raw=1 is the raw newest `limit`, kept apart from the sized page', async () => {
  clearFirstPageCache();
  const sized = await poll('?limit=40');
  const raw = await poll('?limit=40&raw=1');
  assert.equal(raw.items.length, 40);
  assert.deepEqual(raw.items.map((i: any) => i.uuid), sized.items.slice(-40).map((i: any) => i.uuid), 'the newest 40 of the same chat');
  assert.ok(sized.items.length > 40);
  assert.equal((await poll('?limit=40')).items.length, sized.items.length, 'the kept sized page is not the raw one');
});
