/**
 * A Connect card on the routes that read the ledger directly: the chat's GET /api/agents/:id/decisions and a card
 * reference's GET /api/approvals/unified/:id/card. The row holds the RAW spec (the expected account, its domain, the
 * OAuth client NAME); neither route may serve any of it, nor anything to tap, and the masked spec goes only to a
 * client that sends X-Client-Capabilities: connect (lib/connectCard.ts). Runs the real routers against a temp data
 * dir, as snoozedUntilRoutes.test.ts does.
 *
 * Run: npx tsx --test src/routes/connectCardRoutes.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import type { AddressInfo } from 'node:net';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import Database from 'better-sqlite3';

const dir = testTmpDir('connect-routes-');
mkdirSync(join(dir, 'state'));
process.env.ORCHESTRA_DIR = dir;
const DB = join(dir, 'state', 'tasks.db');
const ACCOUNT = 'reader@example.com';
const CLIENT = 'GOOGLE_CLIENT_A';
const SPEC = { provider: 'google', name: 'GMAIL_TOKEN_A', scopes: ['gmail.readonly'], scopes_words: 'read your Gmail',
  seat: 'dev-demo', expires_at: '2027-01-02T00:00:00+00:00', account: ACCOUNT, hd: 'example.com', client: CLIENT };
const LINK = { url: 'https://gateway.example.org/connect/google/start?card=apr_connect_r1', label: 'Connect Google' };

const store = new Database(DB);
store.exec(`CREATE TABLE approval_requests (
  id TEXT PRIMARY KEY, from_agent TEXT, kind TEXT, status TEXT, question TEXT, summary TEXT, options TEXT, menu TEXT,
  risk_level TEXT, reversibility TEXT, answer TEXT, answer_text TEXT, option_n TEXT, answered_by TEXT,
  answer_surface TEXT, answer_device TEXT, created_at TEXT, answered_at TEXT, expires_at TEXT, retired_at TEXT,
  superseded_by TEXT, resumed_at TEXT, resume_acked_at TEXT, op_key TEXT, origin TEXT, evidence TEXT)`);
store.prepare(`INSERT INTO approval_requests (id, from_agent, kind, status, question, options, menu, created_at, op_key,
  evidence) VALUES (?, 'dev-demo', 'connect', 'pending', 'Connect Google: read your Gmail', '["Connect"]', ?, ?, ?, ?)`)
  .run('apr_connect_r1', JSON.stringify({ connect: SPEC }), new Date().toISOString(), 'connect:dev-demo:GMAIL_TOKEN_A:x',
    JSON.stringify({ link: { ...LINK, kind: 'connect', provider: 'google' } }));
store.close();

async function withApp(fn: (get: (path: string, caps?: string) => Promise<any>) => Promise<void>) {
  const { default: agentsRouter } = await import('./agents.js');
  const { default: unifiedRouter } = await import('./unified-approvals.js');
  const app = express();
  app.use(express.json());
  app.use('/api/agents', agentsRouter);
  app.use('/api/approvals/unified', unifiedRouter);
  const server = app.listen(0);
  const base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  try {
    await fn(async (path, caps) => {
      const r = await fetch(base + path, { headers: caps ? { 'x-client-capabilities': caps } : {} });
      return { status: r.status, body: await r.json() };
    });
  } finally { server.close(); }
}

async function cards(get: (p: string, caps?: string) => Promise<any>, caps?: string): Promise<any[]> {
  const d = await get('/api/agents/dev-demo/decisions', caps);
  assert.equal(d.status, 200);
  const c = await get('/api/approvals/unified/apr_connect_r1/card', caps);
  assert.equal(c.status, 200, JSON.stringify(c.body));
  return [(d.body.decisions as any[]).find((x) => x.id === 'apr_connect_r1'), c.body.card];
}

function noRawSpec(card: unknown): void {
  const text = JSON.stringify(card);
  assert.ok(!text.includes(ACCOUNT) && !text.includes(CLIENT) && !text.includes('"hd"'), text);
}

test('without the connect capability: a read-only notice and the plain link on both routes', async () => {
  await withApp(async (get) => {
    for (const card of await cards(get)) {
      assert.ok(card, 'the card is not lost');
      assert.equal(card.menu.read_only, true);
      assert.deepEqual(card.options, []);
      assert.deepEqual(card.link, LINK);
      noRawSpec(card);
    }
  });
});

test('with the connect capability: the masked spec, nothing to tap, on both routes', async () => {
  await withApp(async (get) => {
    for (const card of await cards(get, 'connect')) {
      assert.equal(card.menu.connect.account_masked, 'r•••@example.com');
      assert.equal(card.menu.connect.name, 'GMAIL_TOKEN_A');
      assert.deepEqual(card.options, []);
      noRawSpec(card);
    }
  });
});
