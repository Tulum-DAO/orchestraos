/**
 * People handles: additive columns, normalised lookup, merge.
 * Hermetic: seeds an OLD people table (no new columns) under a temp ORCHESTRA_DIR
 * BEFORE importing the API, so the migration runs against an existing file.
 *
 * Run from api/:
 *   ORCHESTRA_CONFIG=../orchestra.example.toml npx tsx --test src/routes/people.arrays.test.ts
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
const dataDir = testTmpDir('people-api-');
process.env.ORCHESTRA_DIR = dataDir;
process.env.ORCHESTRA_CONFIG = process.env.ORCHESTRA_CONFIG || join(repoRoot, 'orchestra.example.toml');

const OLD_PHONE = '+1 (555) 010-0199';
const OLD_EMAIL = 'Ada@Example.com';
const OLD_ID = 'p_old';

mkdirSync(join(dataDir, 'state'), { recursive: true });
{
  const seed = new Database(join(dataDir, 'state', 'tasks.db'));
  seed.exec(`
    CREATE TABLE people (
      id TEXT PRIMARY KEY,
      tenant_id TEXT NOT NULL,
      name TEXT NOT NULL,
      aliases TEXT,
      title TEXT,
      company TEXT,
      email TEXT,
      phone TEXT,
      linkedin TEXT,
      facebook TEXT,
      instagram TEXT,
      website TEXT,
      relationship TEXT,
      source TEXT,
      context TEXT,
      goals TEXT,
      beliefs TEXT,
      environment TEXT,
      situation TEXT,
      pipeline_id TEXT,
      stage_id TEXT,
      company_slugs TEXT,
      resolved INTEGER NOT NULL DEFAULT 1,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    );
  `);
  seed.prepare(`INSERT INTO people (id, tenant_id, name, aliases, email, phone, relationship, source, created_at, updated_at)
    VALUES (?, 'operator', 'Ada', ?, ?, ?, 'contact', 'test', '2024-01-01T00:00:00.000Z', '2024-01-01T00:00:00.000Z')`)
    .run(OLD_ID, JSON.stringify(['Ada', 'A. L.']), OLD_EMAIL, OLD_PHONE);
  seed.close();
}

const dbMod = await import('../lib/db.js');
const { default: peopleRouter } = await import('./people.js');

const ARRAY_FIELDS = ['aliases', 'channels', 'recording_ids', 'thread_ids', 'phones', 'emails'] as const;

function assertStringArray(v: unknown, label: string) {
  assert.ok(Array.isArray(v), `${label} is a JSON array, got ${typeof v}: ${JSON.stringify(v)}`);
  for (const item of v as unknown[]) assert.equal(typeof item, 'string', label);
}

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
        headers: {
          ...headers,
          ...(data ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } : {}),
        },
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

test('additive migration adds columns and mirrors phone and email once', () => {
  const cols = new Set(dbMod.queryDb<{ name: string }>('PRAGMA table_info(people)').map((c) => c.name));
  for (const col of ['phone', 'email', 'channels', 'recording_ids', 'thread_ids', 'phones', 'emails', 'first_contact', 'last_contact', 'merged_into']) {
    assert.ok(cols.has(col), `missing column ${col}`);
  }
  const row = dbMod.queryDb<any>('SELECT phone, email, phones, emails FROM people WHERE id = ?', [OLD_ID])[0];
  assert.ok(row, 'seeded row survived migration');
  assert.equal(row.phone, OLD_PHONE, 'existing phone column is unchanged');
  assert.equal(row.email, OLD_EMAIL, 'existing email column is unchanged');
  assert.deepEqual(JSON.parse(row.phones), [OLD_PHONE]);
  assert.deepEqual(JSON.parse(row.emails), [OLD_EMAIL]);
  assert.equal(typeof dbMod.applyPeopleAdditions, 'function');
  dbMod.applyPeopleAdditions();
  const again = dbMod.queryDb<any>('SELECT phones, emails FROM people WHERE id = ?', [OLD_ID])[0];
  assert.deepEqual(JSON.parse(again.phones), [OLD_PHONE]);
  assert.deepEqual(JSON.parse(again.emails), [OLD_EMAIL]);
});

test('GET / and GET /:id return aliases and the new arrays as arrays', async () => {
  const list = await req('GET', '/api/people');
  assert.equal(list.status, 200);
  const ada = (list.json.people || []).find((p: any) => p.id === OLD_ID);
  assert.ok(ada, 'seeded person is listed');
  for (const f of ARRAY_FIELDS) assertStringArray(ada[f], `list ${f}`);
  assert.deepEqual(ada.aliases, ['Ada', 'A. L.']);
  assert.deepEqual(ada.phones, [OLD_PHONE]);
  assert.deepEqual(ada.emails, [OLD_EMAIL]);

  const one = await req('GET', `/api/people/${OLD_ID}`);
  assert.equal(one.status, 200);
  for (const f of ARRAY_FIELDS) assertStringArray(one.json[f], `detail ${f}`);
  assert.deepEqual(one.json.aliases, ['Ada', 'A. L.']);
  assert.equal(one.json.phone, one.json.phones[0]);
  assert.equal(one.json.email, one.json.emails[0]);
});

test('PATCH accepts the new columns and keeps phone/email equal to the first array entry', async () => {
  const created = await req('POST', '/api/people', { name: 'Bea', phone: '+1 555 010 0200', email: 'Bea@X.test' });
  assert.equal(created.status, 200);
  const id = created.json.id as string;
  assert.ok(id);

  const patched = await req('PATCH', `/api/people/${id}`, {
    last_contact: '2026-01-02T03:04:05.000Z',
    first_contact: '2025-06-01T00:00:00.000Z',
    channels: ['sms', 'email'],
    recording_ids: ['rec-1'],
    thread_ids: ['thr-1'],
    phones: ['+1 555 010 0201'],
    emails: ['bea.other@x.test'],
    aliases: ['Bea', 'B'],
  });
  assert.equal(patched.status, 200, JSON.stringify(patched.json));

  const got = await req('GET', `/api/people/${id}`);
  assert.equal(got.status, 200);
  assert.equal(got.json.last_contact, '2026-01-02T03:04:05.000Z');
  assert.equal(got.json.first_contact, '2025-06-01T00:00:00.000Z');
  assert.deepEqual(got.json.channels, ['sms', 'email']);
  assert.deepEqual(got.json.recording_ids, ['rec-1']);
  assert.deepEqual(got.json.thread_ids, ['thr-1']);
  assert.deepEqual(got.json.aliases, ['Bea', 'B']);
  assert.deepEqual(got.json.phones, ['+1 555 010 0201']);
  assert.deepEqual(got.json.emails, ['bea.other@x.test']);
  assert.equal(got.json.phone, got.json.phones[0]);
  assert.equal(got.json.email, got.json.emails[0]);
});

test('GET ?phone= and ?email= match a normalised handle and nothing else', async () => {
  const byPhone = await req('GET', '/api/people?phone=' + encodeURIComponent('+15550100199'));
  assert.equal(byPhone.status, 200);
  assert.deepEqual((byPhone.json.people || []).map((p: any) => p.id), [OLD_ID]);

  const byEmail = await req('GET', '/api/people?email=' + encodeURIComponent('  ada@example.com  '));
  assert.deepEqual((byEmail.json.people || []).map((p: any) => p.id), [OLD_ID]);

  const both = await req('GET', '/api/people?phone=' + encodeURIComponent('15550100199') + '&email=' + encodeURIComponent('ada@example.com'));
  assert.deepEqual((both.json.people || []).map((p: any) => p.id), [OLD_ID]);

  const clash = await req('GET', '/api/people?phone=' + encodeURIComponent('+15550100199') + '&email=' + encodeURIComponent('nobody@example.com'));
  assert.deepEqual(clash.json.people || [], []);

  const miss = await req('GET', '/api/people?phone=' + encodeURIComponent('+1999'));
  assert.deepEqual(miss.json.people || [], []);
});

test('POST /merge unions arrays, moves related rows, and tombstones the dropped id', async () => {
  const keep = await req('POST', '/api/people', {
    name: 'Keep',
    aliases: ['K'],
    phones: ['+1 555 010 0300'],
    emails: ['k@example.com'],
    first_contact: '2024-01-01T00:00:00.000Z',
    last_contact: '2024-06-01T00:00:00.000Z',
    channels: ['sms'],
    recording_ids: ['rec-k'],
    thread_ids: ['thr-k'],
  });
  const drop = await req('POST', '/api/people', {
    name: 'Drop',
    aliases: ['K', 'D'],
    phones: ['+15550100300', '+1 555 010 0400'],
    emails: ['d@example.com'],
    first_contact: '2023-01-01T00:00:00.000Z',
    last_contact: '2025-01-01T00:00:00.000Z',
    channels: ['sms', 'call'],
    recording_ids: ['rec-d'],
    thread_ids: ['thr-d'],
  });
  assert.equal(keep.status, 200, JSON.stringify(keep.json));
  assert.equal(drop.status, 200, JSON.stringify(drop.json));
  const keepId = keep.json.id as string;
  const dropId = drop.json.id as string;

  const other = await req('POST', '/api/people', { name: 'Other' });
  const otherId = other.json.id as string;
  assert.equal((await req('POST', `/api/people/${dropId}/connections`, { other_id: otherId, relationship: 'knows' })).status, 200);
  assert.equal((await req('POST', `/api/people/${dropId}/connections`, { other_id: keepId, relationship: 'same' })).status, 200);
  assert.equal((await req('POST', `/api/people/${keepId}/projects`, { project_id: 'proj-shared', role: 'a' })).status, 200);
  assert.equal((await req('POST', `/api/people/${dropId}/projects`, { project_id: 'proj-shared', role: 'b' })).status, 200);
  assert.equal((await req('POST', `/api/people/${dropId}/projects`, { project_id: 'proj-only-drop', role: 'c' })).status, 200);
  assert.equal((await req('POST', `/api/people/${dropId}/activity`, { type: 'note', summary: 'from drop' })).status, 200);

  const merged = await req('POST', '/api/people/merge', { keep: keepId, drop: dropId });
  assert.equal(merged.status, 200, JSON.stringify(merged.json));

  const got = await req('GET', `/api/people/${keepId}`);
  assert.equal(got.json.first_contact, '2023-01-01T00:00:00.000Z');
  assert.equal(got.json.last_contact, '2025-01-01T00:00:00.000Z');
  assert.deepEqual(got.json.aliases, ['K', 'D']);
  assert.deepEqual(got.json.phones, ['+1 555 010 0300', '+1 555 010 0400']);
  assert.deepEqual(got.json.emails, ['k@example.com', 'd@example.com']);
  assert.deepEqual(got.json.channels, ['sms', 'call']);
  assert.deepEqual(got.json.recording_ids, ['rec-k', 'rec-d']);
  assert.deepEqual(got.json.thread_ids, ['thr-k', 'thr-d']);
  assert.equal(got.json.phone, got.json.phones[0]);
  assert.equal(got.json.email, got.json.emails[0]);
  const projectIds = (got.json.projects || []).map((p: any) => p.project_id).sort();
  assert.deepEqual(projectIds, ['proj-only-drop', 'proj-shared']);
  const summaries = (got.json.activity || []).map((a: any) => a.summary);
  assert.ok(summaries.includes('from drop'), JSON.stringify(summaries));
  const others = (got.json.connections || []).map((c: any) => c.other_id);
  assert.ok(others.includes(otherId), JSON.stringify(got.json.connections));
  assert.ok(!others.includes(keepId), 'a merge must not leave a connection from a person to themself');

  const tomb = await req('GET', `/api/people/${dropId}`);
  assert.equal(tomb.status, 200);
  assert.equal(tomb.json.merged_into, keepId);
  assert.deepEqual(tomb.json.activity || [], []);

  const found = await req('GET', '/api/people?phone=' + encodeURIComponent('+15550100400'));
  assert.deepEqual((found.json.people || []).map((p: any) => p.id), [keepId]);

  const same = await req('POST', '/api/people/merge', { keep: keepId, drop: keepId });
  assert.equal(same.status, 400);
  const missing = await req('POST', '/api/people/merge', {});
  assert.equal(missing.status, 400);
  const gone = await req('POST', '/api/people/merge', { keep: 'missing-a', drop: 'missing-b' });
  assert.equal(gone.status, 404);
  const half = await req('POST', '/api/people/merge', { keep: keepId, drop: 'missing-b' });
  assert.equal(half.status, 404);
});

test('PATCH of only the phone or email scalar keeps the other numbers', async () => {
  const created = await req('POST', '/api/people', {
    name: 'Scalar',
    phones: ['+1 555 010 1001', '+1 555 010 1002'],
    emails: ['one@example.com', 'two@example.com'],
  });
  const id = created.json.id as string;
  const patched = await req('PATCH', `/api/people/${id}`, { phone: '+1 555 010 1003' });
  assert.equal(patched.status, 200);
  const got = await req('GET', `/api/people/${id}`);
  assert.deepEqual(got.json.phones, ['+1 555 010 1003', '+1 555 010 1001', '+1 555 010 1002']);
  assert.equal(got.json.phone, '+1 555 010 1003');

  const mailed = await req('PATCH', `/api/people/${id}`, { email: 'three@example.com' });
  assert.equal(mailed.status, 200);
  const afterMail = await req('GET', `/api/people/${id}`);
  assert.deepEqual(afterMail.json.emails, ['three@example.com', 'one@example.com', 'two@example.com']);
  assert.equal(afterMail.json.email, 'three@example.com');

  const cleared = await req('PATCH', `/api/people/${id}`, { phone: '' });
  assert.equal(cleared.status, 200);
  const afterClear = await req('GET', `/api/people/${id}`);
  assert.deepEqual(afterClear.json.phones, ['+1 555 010 1001', '+1 555 010 1002']);
  assert.equal(afterClear.json.phone, '+1 555 010 1001');
});

test('merge refuses a cross-tenant pair and a caller outside the rows tenant', async () => {
  const a = await req('POST', '/api/people', { name: 'Tenant A', tenant_id: 'tenant-a', phones: ['+1 555 010 2001'] });
  const b = await req('POST', '/api/people', { name: 'Tenant B', tenant_id: 'tenant-b', phones: ['+1 555 010 2002'] });
  const cross = await req('POST', '/api/people/merge', { keep: a.json.id, drop: b.json.id });
  assert.equal(cross.status, 403);
  assert.equal((await req('GET', `/api/people/${b.json.id}`)).json.merged_into ?? null, null);
  assert.deepEqual((await req('GET', `/api/people/${a.json.id}`)).json.phones, ['+1 555 010 2001']);

  const left = await req('POST', '/api/people', { name: 'Out left', tenant_id: 'tenant-b' });
  const right = await req('POST', '/api/people', { name: 'Out right', tenant_id: 'tenant-b' });
  const prev = process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS;
  process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS = '1';
  try {
    const scoped = await req('POST', '/api/people/merge', { keep: left.json.id, drop: right.json.id }, {
      'x-orchestra-user': 'member-1',
      'x-orchestra-role': 'member',
      'x-orchestra-client': 'tenant-a',
    });
    assert.equal(scoped.status, 403);
  } finally {
    if (prev === undefined) delete process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS;
    else process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS = prev;
  }
  assert.equal((await req('GET', `/api/people/${right.json.id}`)).json.merged_into ?? null, null);
});

test('a merge that fails partway leaves both rows unchanged', async () => {
  const keep = await req('POST', '/api/people', { name: 'Atomic keep', phones: ['+1 555 010 3001'], aliases: ['Keep'] });
  const drop = await req('POST', '/api/people', { name: 'Atomic drop', phones: ['+1 555 010 3002'], aliases: ['Drop'] });
  assert.equal((await req('POST', `/api/people/${drop.json.id}/activity`, { type: 'note', summary: 'still here' })).status, 200);
  dbMod.execDb(`CREATE TRIGGER people_merged_into_abort BEFORE UPDATE OF merged_into ON people
    BEGIN SELECT RAISE(ABORT, 'merge-abort'); END`);
  try {
    const merged = await req('POST', '/api/people/merge', { keep: keep.json.id, drop: drop.json.id });
    assert.equal(merged.status, 500);
    const keepRow = await req('GET', `/api/people/${keep.json.id}`);
    const dropRow = await req('GET', `/api/people/${drop.json.id}`);
    assert.deepEqual(keepRow.json.phones, ['+1 555 010 3001']);
    assert.deepEqual(keepRow.json.aliases, ['Keep']);
    assert.equal(dropRow.json.merged_into ?? null, null);
    const dropNotes = (dropRow.json.activity || []).map((a: any) => a.summary);
    const keepNotes = (keepRow.json.activity || []).map((a: any) => a.summary);
    assert.ok(dropNotes.includes('still here'), JSON.stringify(dropNotes));
    assert.ok(!keepNotes.includes('still here'), JSON.stringify(keepNotes));
  } finally {
    dbMod.execDb('DROP TRIGGER IF EXISTS people_merged_into_abort');
  }
});

test('lists hide a tombstone unless include_merged=1, and PATCH cannot set merged_into', async () => {
  const pipe = await req('POST', '/api/people/pipelines/create', { name: 'Board', stages: ['Open'] });
  const stageId = `${pipe.json.id}_s0`;
  const keep = await req('POST', '/api/people', { name: 'Shown' });
  const drop = await req('POST', '/api/people', { name: 'Hidden' });
  const loose = await req('POST', '/api/people', { name: 'Loose' });
  assert.equal((await req('PATCH', `/api/people/${drop.json.id}`, { pipeline_id: pipe.json.id, stage_id: stageId })).status, 200);
  assert.equal((await req('PATCH', `/api/people/${loose.json.id}`, { pipeline_id: pipe.json.id, stage_id: '' })).status, 200);
  assert.equal((await req('POST', '/api/people/merge', { keep: keep.json.id, drop: drop.json.id })).status, 200);
  assert.equal((await req('POST', '/api/people/merge', { keep: keep.json.id, drop: loose.json.id })).status, 200);

  const list = await req('GET', '/api/people');
  const ids = (list.json.people || []).map((p: any) => p.id);
  assert.ok(!ids.includes(drop.json.id));
  assert.ok(!ids.includes(loose.json.id));
  assert.ok(ids.includes(keep.json.id));
  const withMerged = await req('GET', '/api/people?include_merged=1');
  const shown = (withMerged.json.people || []).map((p: any) => p.id);
  assert.ok(shown.includes(drop.json.id));
  assert.ok(shown.includes(loose.json.id));

  const board = await req('GET', `/api/people/pipelines/${pipe.json.id}/people`);
  const staged = (board.json.columns || []).flatMap((c: any) => (c.people || []).map((p: any) => p.id));
  const unassigned = (board.json.unassigned || []).map((p: any) => p.id);
  assert.ok(!staged.includes(drop.json.id));
  assert.ok(!unassigned.includes(loose.json.id));
  const boardAll = await req('GET', `/api/people/pipelines/${pipe.json.id}/people?include_merged=1`);
  const stagedAll = (boardAll.json.columns || []).flatMap((c: any) => (c.people || []).map((p: any) => p.id));
  const unassignedAll = (boardAll.json.unassigned || []).map((p: any) => p.id);
  assert.ok(stagedAll.includes(drop.json.id));
  assert.ok(unassignedAll.includes(loose.json.id));

  const fresh = await req('POST', '/api/people', { name: 'No tombstone' });
  const blocked = await req('PATCH', `/api/people/${fresh.json.id}`, { merged_into: keep.json.id, name: 'Still here' });
  assert.equal(blocked.status, 200);
  const after = await req('GET', `/api/people/${fresh.json.id}`);
  assert.equal(after.json.merged_into ?? null, null);
  assert.equal(after.json.name, 'Still here');
});
