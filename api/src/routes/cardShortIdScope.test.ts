/**
 * A scoped caller opening a card by its SHORT id sees exactly what it sees by the full id (review #820): the one
 * waiting card in its scope with that head, never a 409 that names other cards with the same head (an answered one,
 * another agent's). The operator still gets the 409 with every id. Runs the real router, the real scope check and
 * the real `approval.py pending` against a temp store, behind a trusted identity proxy.
 *
 * Run: npx tsx --test src/routes/cardShortIdScope.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import type { AddressInfo } from 'node:net';
import { mkdirSync, writeFileSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

// Before any import that reads them (the data dir and the store path are read once, at import).
const dir = testTmpDir('card-short-scope-');
mkdirSync(join(dir, 'state'), { recursive: true });
mkdirSync(join(dir, 'home', 'runtime'), { recursive: true });
writeFileSync(join(dir, 'registry.json'), JSON.stringify({ agents: { 'dev-demo': { tags: [] }, 'dev-other': { tags: [] } } }));
const DB = join(dir, 'state', 'tasks.db');
process.env.ORCHESTRA_DIR = dir;
process.env.APPROVAL_DB_PATH = DB;
process.env.HOME = join(dir, 'home');                       // no live DDL sentinel arms anything here
process.env.APPROVAL_DDL_ARMED = 'all';                      // ...so the fixture arms every column the route reads
process.env.NTFY_TOKEN_FILE = join(dir, 'no-ntfy-token');   // nothing here may push to a phone

const SCRIPTS = join(dirname(fileURLToPath(import.meta.url)), '..', '..', '..', 'scripts');
// Real cards (ApprovalStore.create), then given fixed ids that share a head, and one answered.
execFileSync('python3', ['-c', `
import sqlite3, sys
sys.path.insert(0, sys.argv[1])
from approval_schema import ApprovalStore
s = ApprovalStore(db_path=sys.argv[2]); s.migrate()
made = [(new, status, s.create(from_agent=agent, question=q, worker_kind="pane"))
        for new, agent, status, q in (("apr_abcdef01_1", "dev-demo", "pending", "Mine, waiting"),
                                      ("apr_abcdef01_2", "dev-other", "approved", "Another agent, answered"),
                                      ("apr_0a0b0c0d_9", "dev-other", "pending", "Another agent, waiting"))]
c = sqlite3.connect(sys.argv[2], timeout=30)
for new, status, rid in made:
    c.execute("UPDATE approval_requests SET id = ?, status = ? WHERE id = ?", (new, status, rid))
c.commit(); c.close()
`, SCRIPTS, DB], { stdio: ['ignore', 'ignore', 'inherit'] });

const MINE = { 'x-orchestra-user': 'u', 'x-orchestra-role': 'member', 'x-orchestra-allowed-agents': 'dev-demo' };
const OPERATOR = { 'x-orchestra-user': 'op', 'x-orchestra-role': 'admin', 'x-orchestra-allowed-agents': '*' };

async function withApp(fn: (get: (path: string, h: Record<string, string>) => Promise<{ status: number; body: any }>) => Promise<void>) {
  const prev = process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS;
  process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS = '1';
  const { default: unifiedRouter } = await import('./unified-approvals.js');
  const app = express();
  app.use(express.json());
  app.use('/api/approvals/unified', unifiedRouter);
  const server = app.listen(0);
  const base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  try {
    await fn(async (path, headers) => {
      const r = await fetch(base + path, { headers });
      const t = await r.text();
      try { return { status: r.status, body: JSON.parse(t) }; } catch { throw new Error(`${r.status} ${t.slice(0, 300)}`); }
    });
  } finally {
    server.close();
    if (prev === undefined) delete process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS;
    else process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS = prev;
  }
}

test('control: the scoped caller opens its own waiting card by full id, and not another agent\'s', async () => {
  await withApp(async (get) => {
    const r = await get('/api/approvals/unified/apr_abcdef01_1/card', MINE);
    assert.equal(r.status, 200, JSON.stringify(r.body));
    assert.equal((await get('/api/approvals/unified/apr_0a0b0c0d_9/card', MINE)).status, 404);
    assert.equal((await get('/api/approvals/unified/apr_abcdef01_2/card', MINE)).status, 404);
  });
});

test('by short id the scoped caller gets its own card, and no other id with that head is named', async () => {
  await withApp(async (get) => {
    const r = await get('/api/approvals/unified/apr_abcdef01/card', MINE);
    assert.equal(r.status, 200, JSON.stringify(r.body));
    assert.equal(r.body.card.id, 'apr_abcdef01_1');
    assert.ok(!JSON.stringify(r.body).includes('apr_abcdef01_2'));
    assert.equal((await get('/api/approvals/unified/apr_0a0b0c0d/card', MINE)).status, 404);
  });
});

test('the operator gets the 409 naming every card with that head', async () => {
  await withApp(async (get) => {
    const r = await get('/api/approvals/unified/apr_abcdef01/card', OPERATOR);
    assert.equal(r.status, 409, JSON.stringify(r.body));
    assert.deepEqual(r.body.ids, ['apr_abcdef01_1', 'apr_abcdef01_2']);
    assert.equal(r.body.more, false);
  });
});
