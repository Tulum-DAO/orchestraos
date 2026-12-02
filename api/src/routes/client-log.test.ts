/**
 * POST /api/client-log/:kind: one log line per report, nothing stored, cross-site writes refused, 2 KB cap, one per
 * kind per client per minute. Injected log + clock; no real API.
 * Run: npx tsx --test src/routes/client-log.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import http from 'node:http';
import { createClientLogRouter, GLOBAL_PER_MIN, MAX_BYTES, WINDOW_MS, type ClientLogDeps } from './client-log.js';

function rig(over: Partial<ClientLogDeps> = {}) {
  const lines: string[] = [];
  let t = 1_000_000;
  const deps: ClientLogDeps = {
    log: (l) => lines.push(l),
    now: () => t,
    originAllowed: (o) => o === 'https://dash.test',
    ...over,
  };
  const app = express();
  app.use(express.json({ limit: '10mb' }));   // as server.ts: the global JSON parser runs first
  app.use('/api', createClientLogRouter(deps));
  return { app, lines, advance: (ms: number) => { t += ms; } };
}

async function post(app: express.Express, path: string, body: string, headers: Record<string, string> = {}) {
  const server = app.listen(0);
  const port = (server.address() as any).port;
  try {
    return await new Promise<{ status: number; body: string }>((resolve, reject) => {
      const r = http.request({ host: '127.0.0.1', port, path, method: 'POST',
        headers: { 'Content-Type': 'text/plain;charset=UTF-8', 'Content-Length': Buffer.byteLength(body), ...headers } }, (res) => {
        let out = '';
        res.on('data', (c) => (out += c));
        res.on('end', () => resolve({ status: res.statusCode || 0, body: out }));
      });
      r.on('error', reject);
      r.end(body);
    });
  } finally {
    server.close();
  }
}

const NOTE = { kind: 'composer-gap', seat: 'gm', gap_px: 190, vh: 900, boxes: { pill: 40, dock: 0, parent: 950 },
  under: [{ el: 'div.dock-spacer', top: 710, h: 190 }], bundle: 'index-x.js', at: '2026-12-01T17:00:00Z' };

test('a beacon (text/plain JSON) writes exactly one log line and answers 204', async () => {
  const { app, lines } = rig();
  const r = await post(app, '/api/client-log/composer-gap', JSON.stringify(NOTE), { 'Sec-Fetch-Site': 'same-origin' });
  assert.equal(r.status, 204);
  assert.equal(lines.length, 1);
  assert.equal(lines[0], `[client-log] kind=composer-gap ${JSON.stringify(NOTE)}`);
});

test('application/json works too (the global parser already read it)', async () => {
  const { app, lines } = rig();
  const r = await post(app, '/api/client-log/composer-gap', JSON.stringify(NOTE), { 'Content-Type': 'application/json' });
  assert.equal(r.status, 204);
  assert.equal(lines.length, 1);
});

test('a newline inside a value stays on one line', async () => {
  const { app, lines } = rig();
  const r = await post(app, '/api/client-log/composer-gap', JSON.stringify({ el: 'a\nb\r\nc' }));
  assert.equal(r.status, 204);
  assert.equal(lines.length, 1);
  assert.ok(!/[\r\n]/.test(lines[0]), lines[0]);
});

test('a write another site started is refused and logs nothing', async () => {
  for (const headers of [{ 'Sec-Fetch-Site': 'cross-site' }, { 'Sec-Fetch-Site': 'same-site' }, { Origin: 'https://evil.test' }] as Record<string, string>[]) {
    const { app, lines } = rig();
    const r = await post(app, '/api/client-log/composer-gap', JSON.stringify(NOTE), headers);
    assert.equal(r.status, 403, JSON.stringify(headers));
    assert.equal(lines.length, 0);
  }
  const { app, lines } = rig();
  const ok = await post(app, '/api/client-log/composer-gap', JSON.stringify(NOTE), { Origin: 'https://dash.test' });
  assert.equal(ok.status, 204);
  assert.equal(lines.length, 1);
});

test('a body over 2 KB is refused and logs nothing (text/plain and JSON)', async () => {
  const big = JSON.stringify({ pad: 'x'.repeat(MAX_BYTES) });
  for (const type of ['text/plain;charset=UTF-8', 'application/json']) {
    const { app, lines } = rig();
    const r = await post(app, '/api/client-log/composer-gap', big, { 'Content-Type': type });
    assert.equal(r.status, 413, type);
    assert.equal(lines.length, 0);
  }
});

test('a bad kind, a non-JSON body or a non-object body is refused and logs nothing', async () => {
  const { app, lines } = rig();
  assert.equal((await post(app, '/api/client-log/Bad_Kind', '{}')).status, 400);
  assert.equal((await post(app, `/api/client-log/${'k'.repeat(41)}`, '{}')).status, 400);
  assert.equal((await post(app, '/api/client-log/composer-gap', 'not json')).status, 400);
  assert.equal((await post(app, '/api/client-log/composer-gap', '[1,2]')).status, 400);
  assert.equal((await post(app, '/api/client-log/composer-gap', '"text"')).status, 400);
  assert.equal(lines.length, 0);
});

test('one line per kind per client per minute; another kind is its own budget', async () => {
  const { app, lines, advance } = rig();
  const body = JSON.stringify(NOTE);
  assert.equal((await post(app, '/api/client-log/composer-gap', body)).status, 204);
  assert.equal((await post(app, '/api/client-log/composer-gap', body)).status, 429);
  assert.equal((await post(app, '/api/client-log/other-trip', body)).status, 204);
  advance(WINDOW_MS - 1);
  assert.equal((await post(app, '/api/client-log/composer-gap', body)).status, 429);
  advance(1);
  assert.equal((await post(app, '/api/client-log/composer-gap', body)).status, 204);
  assert.equal(lines.length, 3);
});

test('two clients behind the dashboard proxy each get their own budget (the LAST forwarded address)', async () => {
  const { app, lines } = rig();
  const body = JSON.stringify(NOTE);
  assert.equal((await post(app, '/api/client-log/composer-gap', body, { 'X-Forwarded-For': '100.1.1.1' })).status, 204);
  assert.equal((await post(app, '/api/client-log/composer-gap', body, { 'X-Forwarded-For': '100.2.2.2' })).status, 204);
  assert.equal((await post(app, '/api/client-log/composer-gap', body, { 'X-Forwarded-For': '100.1.1.1' })).status, 429);
  assert.equal(lines.length, 2);
});

test('a caller-written first X-Forwarded-For entry buys no new budget', async () => {
  const { app, lines } = rig();
  const body = JSON.stringify(NOTE);
  // The proxy passes the caller's header through; Tailscale Serve appends the real address last.
  assert.equal((await post(app, '/api/client-log/composer-gap', body, { 'X-Forwarded-For': '1.1.1.1, 100.9.9.9' })).status, 204);
  assert.equal((await post(app, '/api/client-log/composer-gap', body, { 'X-Forwarded-For': '2.2.2.2, 100.9.9.9' })).status, 429);
  assert.equal((await post(app, '/api/client-log/composer-gap', body, { 'X-Forwarded-For': '3.3.3.3, 100.9.9.9', 'User-Agent': 'other' })).status, 429);
  assert.equal(lines.length, 1);
});

test('at most GLOBAL_PER_MIN lines a minute in all, whatever kind or address', async () => {
  const { app, lines, advance } = rig();
  const body = JSON.stringify(NOTE);
  for (let i = 0; i < GLOBAL_PER_MIN; i++) {
    assert.equal((await post(app, `/api/client-log/k${i}`, body, { 'X-Forwarded-For': `100.0.0.${i}` })).status, 204);
  }
  assert.equal((await post(app, '/api/client-log/one-more', body, { 'X-Forwarded-For': '100.0.1.1' })).status, 429);
  assert.equal(lines.length, GLOBAL_PER_MIN);
  advance(WINDOW_MS);
  assert.equal((await post(app, '/api/client-log/one-more', body, { 'X-Forwarded-For': '100.0.1.1' })).status, 204);
});

test('DEL, C1 controls and U+2028/U+2029 are escaped in the line', async () => {
  const { app, lines } = rig();
  const r = await post(app, '/api/client-log/composer-gap', JSON.stringify({ el: 'a\u007fb\u009bc\u2028d\u2029e' }));
  assert.equal(r.status, 204);
  assert.ok(!/[\u007f-\u009f\u2028\u2029]/.test(lines[0]), JSON.stringify(lines[0]));
  assert.ok(lines[0].includes('\\u2028') && lines[0].includes('\\u009b'), lines[0]);
});

test('a chunked body over 2 KB (no Content-Length) is refused as JSON 413 and logs nothing', async () => {
  const big = JSON.stringify({ pad: 'x'.repeat(MAX_BYTES) });
  for (const type of ['text/plain;charset=UTF-8', 'application/json']) {
    const { app, lines } = rig();
    const server = app.listen(0);
    const port = (server.address() as any).port;
    try {
      const r = await new Promise<{ status: number; body: string }>((resolve, reject) => {
        const q = http.request({ host: '127.0.0.1', port, path: '/api/client-log/composer-gap', method: 'POST',
          headers: { 'Content-Type': type, 'Transfer-Encoding': 'chunked' } }, (res) => {
          let out = '';
          res.on('data', (c) => (out += c));
          res.on('end', () => resolve({ status: res.statusCode || 0, body: out }));
        });
        q.on('error', reject);
        q.write(big.slice(0, 1000));
        q.end(big.slice(1000));
      });
      assert.equal(r.status, 413, type);
      assert.equal(JSON.parse(r.body).ok, false, r.body);
      assert.equal(lines.length, 0);
    } finally {
      server.close();
    }
  }
});
