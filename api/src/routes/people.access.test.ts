/**
 * People routes: principal, tenant and record checks on EVERY path (ARTURO-V3 P0.1, R18; audit 2 P0: GET /api/people/:id
 * was an unauthenticated read). SYNTHETIC tenants and records only.
 *
 * Runs with an authenticating proxy declared (ORCHESTRA_API_TRUST_IDENTITY_HEADERS=1), the only mode in which the API
 * knows who is calling: no identity -> 401; a member scoped to one client never sees, changes or links another
 * tenant's record (404, the same answer as a missing id, so existence does not leak); an admin sees all.
 *
 * Run from api/:
 *   ORCHESTRA_CONFIG=../orchestra.example.toml npx tsx --test src/routes/people.access.test.ts
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import express from 'express';
import http from 'node:http';
import Database from 'better-sqlite3';
import { testTmpDir } from '../lib/testTmp.js';

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), '..', '..', '..');
const dataDir = testTmpDir('people-access-');
process.env.ORCHESTRA_DIR = dataDir;
process.env.ORCHESTRA_CONFIG = process.env.ORCHESTRA_CONFIG || join(repoRoot, 'orchestra.example.toml');
process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS = '1';
mkdirSync(join(dataDir, 'state'), { recursive: true });

await import('../lib/db.js');
const { default: peopleRouter } = await import('./people.js');

const NOW = '2024-01-01T00:00:00.000Z';
{
  const db = new Database(join(dataDir, 'state', 'tasks.db'));
  const person = db.prepare(`INSERT INTO people (id, tenant_id, name, relationship, source, created_at, updated_at)
    VALUES (?, ?, ?, 'contact', 'test', ?, ?)`);
  person.run('p_a1', 'tenant-a', 'Synthetic A One', NOW, NOW);
  person.run('p_a2', 'tenant-a', 'Synthetic A Two', NOW, NOW);
  person.run('p_b1', 'tenant-b', 'Synthetic B One', NOW, NOW);   // the target of the change/delete attempts
  person.run('p_b2', 'tenant-b', 'Synthetic B Two', NOW, NOW);   // read-only target: the pipeline and admin checks
  const conn = db.prepare(`INSERT INTO person_connections (id, tenant_id, person_a, person_b, relationship, context, created_at)
    VALUES (?, ?, ?, ?, 'knows', NULL, ?)`);
  conn.run('c_aa', 'tenant-a', 'p_a1', 'p_a2', NOW);
  conn.run('c_ab', 'tenant-b', 'p_a1', 'p_b1', NOW);   // a cross-tenant edge: A's view must not name B's person
  db.prepare(`INSERT INTO pipelines (id, tenant_id, name, color, created_at) VALUES ('pl_b', 'tenant-b', 'B pipe', '#000000', ?)`).run(NOW);
  db.prepare(`INSERT INTO pipeline_stages (id, pipeline_id, tenant_id, name, sort_order, created_at) VALUES ('st_b', 'pl_b', 'tenant-b', 'New', 0, ?)`).run(NOW);
  db.prepare(`UPDATE people SET pipeline_id = 'pl_b', stage_id = 'st_b' WHERE id = 'p_b2'`).run();
  db.close();
}

const MEMBER_A = { 'x-orchestra-user': 'synthetic-a', 'x-orchestra-role': 'member', 'x-orchestra-client': 'tenant-a' };
const ADMIN = { 'x-orchestra-user': 'synthetic-admin', 'x-orchestra-role': 'admin' };

async function req(method: string, path: string, body?: unknown, headers: Record<string, string> = {}): Promise<{ status: number; json: any }> {
  const app = express();
  app.use(express.json());
  app.use('/api/people', peopleRouter);
  const server = http.createServer(app);
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', () => resolve()));
  const port = (server.address() as any).port;
  try {
    return await new Promise((resolve, reject) => {
      const data = body === undefined ? undefined : JSON.stringify(body);
      const r = http.request({
        host: '127.0.0.1', port, path, method,
        headers: { ...headers, ...(data ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } : {}) },
      }, (res) => {
        let out = '';
        res.on('data', (c) => (out += c));
        res.on('end', () => {
          let json: any = {};
          try { json = out ? JSON.parse(out) : {}; } catch { json = { raw: out }; }
          resolve({ status: res.statusCode || 0, json });
        });
      });
      r.on('error', reject);
      if (data) r.write(data);
      r.end();
    });
  } finally {
    server.closeAllConnections?.();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
}

function row(id: string): any {
  const db = new Database(join(dataDir, 'state', 'tasks.db'), { readonly: true });
  try { return db.prepare('SELECT * FROM people WHERE id = ?').get(id); } finally { db.close(); }
}

test('no identity: every people route answers 401 and reads nothing', async () => {
  for (const [m, p, b] of [['GET', '/api/people'], ['GET', '/api/people/p_a1'], ['PATCH', '/api/people/p_a1', { name: 'x' }],
    ['DELETE', '/api/people/p_a1'], ['POST', '/api/people/p_a1/connections', { other_id: 'p_a2', relationship: 'knows' }],
    ['POST', '/api/people/p_a1/projects', { project_id: 'pr1' }], ['POST', '/api/people/p_a1/activity', { type: 'note', summary: 's' }],
    ['GET', '/api/people/pipelines/all'], ['GET', '/api/people/pipelines/pl_b/people']] as [string, string, unknown?][]) {
    const r = await req(m, p, b);
    assert.equal(r.status, 401, `${m} ${p} -> ${r.status} ${JSON.stringify(r.json).slice(0, 120)}`);
  }
  assert.equal(row('p_a1').name, 'Synthetic A One');
});

test('a member never reads another tenant\'s person: 404, like a missing id', async () => {
  const r = await req('GET', '/api/people/p_b1', undefined, MEMBER_A);
  assert.equal(r.status, 404, JSON.stringify(r.json).slice(0, 200));
  assert.ok(!JSON.stringify(r.json).includes('Synthetic B One'));
});

test('a member reads its own person, and its connections never name another tenant\'s person', async () => {
  const r = await req('GET', '/api/people/p_a1', undefined, MEMBER_A);
  assert.equal(r.status, 200);
  assert.equal(r.json.name, 'Synthetic A One');
  const others = (r.json.connections || []).map((c: any) => c.other?.id);
  assert.deepEqual(others, ['p_a2']);
  assert.ok(!JSON.stringify(r.json).includes('Synthetic B One'));
});

test('a member cannot change, delete or link another tenant\'s person', async () => {
  for (const [m, p, b] of [['PATCH', '/api/people/p_b1', { name: 'changed' }], ['DELETE', '/api/people/p_b1'],
    ['POST', '/api/people/p_b1/connections', { other_id: 'p_a1', relationship: 'knows' }],
    ['POST', '/api/people/p_a1/connections', { other_id: 'p_b1', relationship: 'knows' }],
    ['POST', '/api/people/p_b1/projects', { project_id: 'pr1' }],
    ['POST', '/api/people/p_b1/activity', { type: 'note', summary: 's' }]] as [string, string, unknown?][]) {
    const r = await req(m, p, b, MEMBER_A);
    assert.equal(r.status, 404, `${m} ${p} -> ${r.status}`);
  }
  assert.equal(row('p_b1').name, 'Synthetic B One');
});

test('a member listing another tenant\'s pipeline sees none of its people', async () => {
  const r = await req('GET', '/api/people/pipelines/pl_b/people', undefined, MEMBER_A);
  assert.ok(r.status === 404 || !JSON.stringify(r.json).includes('Synthetic B Two'), `${r.status} ${JSON.stringify(r.json).slice(0, 200)}`);
  // control: the admin does see it, so the check above is not passing on an empty pipeline
  assert.ok(JSON.stringify((await req('GET', '/api/people/pipelines/pl_b/people', undefined, ADMIN)).json).includes('Synthetic B Two'));
});

test('control: an admin reads any tenant\'s person', async () => {
  const r = await req('GET', '/api/people/p_b2', undefined, ADMIN);
  assert.equal(r.status, 200);
  assert.equal(r.json.name, 'Synthetic B Two');
});
