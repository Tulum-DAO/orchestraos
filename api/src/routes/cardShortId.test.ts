/**
 * A card chip opens a card by the SHORT id agents write in chat (Shaw order 2026-12-03, gm msg_d2959ffb):
 * GET /api/approvals/unified/<apr_ + 8 hex>/card answers with the same body as the full id (card.id is the FULL id),
 * in any state; 404 when no card has that head; 409 { error, ids } when more than one does. The scope check counts
 * a short id only when exactly one pending card has that head. Runs the real router against a temp data dir.
 *
 * Run: npx tsx --test src/routes/cardShortId.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import type { AddressInfo } from 'node:net';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import Database from 'better-sqlite3';

const dir = testTmpDir('card-short-id-');
mkdirSync(join(dir, 'state'));
process.env.ORCHESTRA_DIR = dir;
const DB = join(dir, 'state', 'tasks.db');

const store = new Database(DB);
store.exec(`CREATE TABLE approval_requests (
  id TEXT PRIMARY KEY, from_agent TEXT, kind TEXT, status TEXT, question TEXT, summary TEXT, options TEXT, menu TEXT,
  risk_level TEXT, reversibility TEXT, answer TEXT, answer_text TEXT, option_n TEXT, answered_by TEXT,
  answer_surface TEXT, answer_device TEXT, created_at TEXT, answered_at TEXT, expires_at TEXT, retired_at TEXT,
  superseded_by TEXT, resumed_at TEXT, resume_acked_at TEXT, op_key TEXT, origin TEXT)`);
const add = store.prepare(`INSERT INTO approval_requests (id, from_agent, kind, status, question, answer, answered_at,
  created_at, op_key) VALUES (?, 'dev-demo', 'approval', ?, ?, ?, ?, ?, ?)`);
const now = new Date().toISOString();
add.run('apr_539091a7_93834637', 'approved', 'Merge the fix?', 'approve', now, now, 'k1');   // answered
add.run('apr_0a0b0c0d_11', 'pending', 'Restart now?', null, null, now, 'k2');               // waiting
add.run('apr_abcdef01_1', 'pending', 'First of two', null, null, now, 'k3');                // two cards, one head
add.run('apr_abcdef01_2', 'retired', 'Second of two', null, null, now, 'k4');
add.run('apr_fedcba98_7', 'pending', 'A longer head', null, null, now, 'k5');                // apr_fedcba9 is not its head
store.close();

async function withApp(fn: (get: (path: string) => Promise<{ status: number; body: any }>) => Promise<void>) {
  const { default: unifiedRouter } = await import('./unified-approvals.js');
  const app = express();
  app.use(express.json());
  app.use('/api/approvals/unified', unifiedRouter);
  const server = app.listen(0);
  const base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  try {
    await fn(async (path) => {
      const r = await fetch(base + path);
      const t = await r.text(); try { return { status: r.status, body: JSON.parse(t) }; } catch { throw new Error(`${r.status} ${t.slice(0, 400)}`); }
    });
  } finally { server.close(); }
}

test('a short id opens an answered card, with its full id', async () => {
  await withApp(async (get) => {
    const r = await get('/api/approvals/unified/apr_539091a7/card');
    assert.equal(r.status, 200, JSON.stringify(r.body));
    assert.equal(r.body.card.id, 'apr_539091a7_93834637');
    assert.equal(r.body.card.question, 'Merge the fix?');
    // The same body as the full id.
    const full = await get('/api/approvals/unified/apr_539091a7_93834637/card');
    assert.deepEqual(r.body, full.body);
  });
});

test('a short id opens a waiting card', async () => {
  await withApp(async (get) => {
    const r = await get('/api/approvals/unified/apr_0a0b0c0d/card');
    assert.equal(r.status, 200, JSON.stringify(r.body));
    assert.equal(r.body.card.id, 'apr_0a0b0c0d_11');
  });
});

test('no card with that head is 404; a head is never a prefix of a longer id', async () => {
  await withApp(async (get) => {
    assert.equal((await get('/api/approvals/unified/apr_00000000/card')).status, 404);
    assert.equal((await get('/api/approvals/unified/apr_fedcba9/card')).status, 404);
    assert.equal((await get('/api/approvals/unified/apr_fedcba98_/card')).status, 404);
  });
});

test('two cards with one head: 409 naming both', async () => {
  await withApp(async (get) => {
    const r = await get('/api/approvals/unified/apr_abcdef01/card');
    assert.equal(r.status, 409, JSON.stringify(r.body));
    assert.deepEqual(r.body.ids, ['apr_abcdef01_1', 'apr_abcdef01_2']);
    assert.ok(r.body.error);
    assert.equal(r.body.more, false);
  });
});

test('scope: a short id names a pending card only when exactly one has that head', async () => {
  const { pendingAgentOf } = await import('./unified-approvals.js');
  const rows = [
    { id: 'apr_0a0b0c0d_11', from_agent: 'dev-demo' },
    { id: 'apr_abcdef01_1', from_agent: 'dev-a' },
    { id: 'apr_abcdef01_2', from_agent: 'dev-b' },
  ];
  assert.equal(pendingAgentOf(rows, 'apr_0a0b0c0d'), 'dev-demo');
  assert.equal(pendingAgentOf(rows, 'apr_0a0b0c0d_11'), 'dev-demo');
  assert.equal(pendingAgentOf(rows, 'apr_abcdef01'), null, 'ambiguous: no agent, so a scoped caller gets 404');
  assert.equal(pendingAgentOf(rows, 'apr_0a0b0c0'), null);
  assert.equal(pendingAgentOf(rows, 'apr_12345678'), null);
});
