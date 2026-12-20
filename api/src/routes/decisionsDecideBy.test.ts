/**
 * A card's due time reaches the chat: GET /api/agents/:id/decisions and a card reference's
 * GET /api/approvals/unified/:id/card carry decide_by / decide_by_at, read from the same text (summary, else question)
 * and the same helper as the Approvals list, so a card shows one due time wherever it is drawn.
 * Runs the real routers against a temp data dir.
 *
 * Run: npx tsx --test src/routes/decisionsDecideBy.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import type { AddressInfo } from 'node:net';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import Database from 'better-sqlite3';

const dir = testTmpDir('decisions-decide-by-');
mkdirSync(join(dir, 'state'));
process.env.ORCHESTRA_DIR = dir;
const DB = join(dir, 'state', 'tasks.db');

// Due tomorrow at 15:00 UTC, written as "Mon D, 3:00 PM UTC": the label makes the instant independent of the
// install's own zone.
const created = new Date();
const due = new Date(Date.UTC(created.getUTCFullYear(), created.getUTCMonth(), created.getUTCDate() + 1, 15, 0, 0));
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][due.getUTCMonth()];
const WHEN = `${MON} ${due.getUTCDate()}, 3:00 PM UTC`;
const DUE_AT = `${due.toISOString().slice(0, 10)}T15:00:00+00:00`;

const store = new Database(DB);
store.exec(`CREATE TABLE approval_requests (
  id TEXT PRIMARY KEY, from_agent TEXT, kind TEXT, status TEXT, question TEXT, summary TEXT, options TEXT, menu TEXT,
  risk_level TEXT, reversibility TEXT, answer TEXT, answer_text TEXT, option_n TEXT, answered_by TEXT,
  answer_surface TEXT, answer_device TEXT, created_at TEXT, answered_at TEXT, expires_at TEXT, retired_at TEXT,
  superseded_by TEXT, resumed_at TEXT, resume_acked_at TEXT, op_key TEXT, origin TEXT)`);
const ins = store.prepare(`INSERT INTO approval_requests (id, from_agent, kind, status, question, summary, options, created_at)
  VALUES (?, 'dev-demo', 'approval', 'pending', ?, ?, '[]', ?)`);
ins.run('apr_due_summary', 'Ship it?', `Decide by: ${WHEN} · If no answer: it waits · Cost of waiting: none`, created.toISOString());
ins.run('apr_due_question', `Decide by: ${WHEN} · Ship it?`, null, created.toISOString());
ins.run('apr_due_none', 'Ship it?', 'No due time here.', created.toISOString());
store.close();

async function withApp(fn: (get: (path: string) => Promise<any>) => Promise<void>) {
  const { default: agentsRouter } = await import('./agents.js');
  const { default: unifiedRouter } = await import('./unified-approvals.js');
  const app = express();
  app.use(express.json());
  app.use('/api/agents', agentsRouter);
  app.use('/api/approvals/unified', unifiedRouter);
  const server = app.listen(0);
  const base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  try {
    await fn(async (path) => {
      const r = await fetch(base + path);
      return { status: r.status, body: await r.json() };
    });
  } finally { server.close(); }
}

test('the chat decisions feed carries decide_by / decide_by_at, from the summary or else the question', async () => {
  await withApp(async (get) => {
    const r = await get('/api/agents/dev-demo/decisions');
    assert.equal(r.status, 200);
    const by = Object.fromEntries((r.body.decisions as any[]).map((d) => [d.id, d]));
    assert.deepEqual([by.apr_due_summary.decide_by, by.apr_due_summary.decide_by_at], [WHEN, DUE_AT]);
    assert.deepEqual([by.apr_due_question.decide_by, by.apr_due_question.decide_by_at], [WHEN, DUE_AT]);
    assert.deepEqual([by.apr_due_none.decide_by, by.apr_due_none.decide_by_at], [null, null]);
  });
});

test('a card opened by reference carries the same due time as the feed', async () => {
  await withApp(async (get) => {
    const c = await get('/api/approvals/unified/apr_due_summary/card');
    assert.equal(c.status, 200);
    assert.deepEqual([c.body.card.decide_by, c.body.card.decide_by_at], [WHEN, DUE_AT]);
    const n = await get('/api/approvals/unified/apr_due_none/card');
    assert.deepEqual([n.body.card.decide_by, n.body.card.decide_by_at], [null, null]);
  });
});
