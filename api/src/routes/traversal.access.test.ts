/**
 * Path traversal through an id in the URL (ARTURO-V3 P0.1, R18, item 5). Express decodes a route parameter, so
 * `..%2Fx` arrives as `../x`, and these routes pasted it into a file path:
 *   GET    /api/messages/thread/:conversationId  -> read any <...>.jsonl (transcripts included)
 *   PATCH  /api/tasks/:id                        -> rewrite any <...>.json with fields from the body
 *   DELETE /api/tasks/:id                        -> move any <...>.json into tasks/archived/
 * A bad id must be refused (400) before any file is touched. SYNTHETIC files in a temp data dir only.
 *
 * Run from api/:
 *   ORCHESTRA_CONFIG=../orchestra.example.toml npx tsx --test src/routes/traversal.access.test.ts
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync, readFileSync, existsSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import express from 'express';
import http from 'node:http';
import { testTmpDir } from '../lib/testTmp.js';

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), '..', '..', '..');
const dataDir = testTmpDir('traversal-');
process.env.ORCHESTRA_DIR = dataDir;   // both routers read it at import time
process.env.ORCHESTRA_CONFIG = process.env.ORCHESTRA_CONFIG || join(repoRoot, 'orchestra.example.toml');
mkdirSync(join(dataDir, 'state', 'conversations'), { recursive: true });
mkdirSync(join(dataDir, 'tasks'), { recursive: true });

const { default: messagesRouter } = await import('./messages.js');
const { default: tasksRouter } = await import('./tasks.js');

function app() {
  const a = express();
  a.use(express.json());
  a.use('/api/messages', messagesRouter);
  a.use('/api/tasks', tasksRouter);
  return a;
}

async function call(method: string, path: string, body?: unknown) {
  const server = app().listen(0);
  const port = (server.address() as any).port;
  try {
    return await new Promise<{ status: number; text: string }>((resolve, reject) => {
      const payload = body === undefined ? '' : JSON.stringify(body);
      const req = http.request({ host: '127.0.0.1', port, path, method,
        headers: payload ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(payload) } : {} }, (res) => {
        let data = '';
        res.on('data', (c) => (data += c));
        res.on('end', () => resolve({ status: res.statusCode || 0, text: data }));
      });
      req.on('error', reject);
      req.end(payload || undefined);
    });
  } finally {
    server.close();
  }
}

test('GET /api/messages/thread/..%2F..%2Fsecret is refused and reads nothing outside conversations/', async () => {
  writeFileSync(join(dataDir, 'secret-transcript.jsonl'), JSON.stringify({ created: '1', words: 'private-marker-7731' }) + '\n');
  const r = await call('GET', '/api/messages/thread/..%2F..%2Fsecret-transcript');
  assert.equal(r.status, 400, r.text);
  assert.ok(!r.text.includes('private-marker-7731'), 'the outside file leaked');
});

test('GET /api/messages/thread/<a real id> still reads that thread', async () => {
  writeFileSync(join(dataDir, 'state', 'conversations', 'conv_0a1b2c3d4e5f.jsonl'), JSON.stringify({ created: '1', id: 'm1' }) + '\n');
  const r = await call('GET', '/api/messages/thread/conv_0a1b2c3d4e5f');
  assert.equal(r.status, 200);
  assert.equal(JSON.parse(r.text).count, 1);
});

test('PATCH /api/tasks/..%2Fvictim is refused and the outside file is unchanged', async () => {
  const victim = join(dataDir, 'victim.json');
  writeFileSync(victim, JSON.stringify({ keep: true }));
  const r = await call('PATCH', '/api/tasks/..%2Fvictim', { status: 'pwned' });
  assert.equal(r.status, 400, r.text);
  assert.deepEqual(JSON.parse(readFileSync(victim, 'utf-8')), { keep: true });
});

test('DELETE /api/tasks/..%2Fvictim2 is refused and the outside file stays where it is', async () => {
  const victim = join(dataDir, 'victim2.json');
  writeFileSync(victim, JSON.stringify({ keep: true }));
  const r = await call('DELETE', '/api/tasks/..%2Fvictim2');
  assert.equal(r.status, 400, r.text);
  assert.ok(existsSync(victim), 'the outside file was moved');
});

test('PATCH and DELETE on a real task id still work', async () => {
  const id = 'task_20270102120000_42';
  writeFileSync(join(dataDir, 'tasks', `${id}.json`), JSON.stringify({ task_id: id, status: 'pending' }));
  const p = await call('PATCH', `/api/tasks/${id}`, { status: 'done' });
  assert.equal(p.status, 200, p.text);
  assert.equal(JSON.parse(p.text).status, 'done');
  const d = await call('DELETE', `/api/tasks/${id}`);
  assert.equal(d.status, 200, d.text);
  assert.ok(existsSync(join(dataDir, 'tasks', 'archived', `${id}.json`)));
});
