/**
 * /api/brief/:key (GET) and /api/brief/:key/seen (POST): the web's path to a person brief (contract now-tray v1.6),
 * and person ids on /api/away/tray/act. Pure over an injected fetch; nothing here opens a socket to a real gateway.
 * Run: ORCHESTRA_CONFIG=../orchestra.example.toml npx tsx --test src/routes/away.brief.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import http from 'node:http';
import { createAwayRouter, type AwayDeps } from './away.js';

type Call = { url: string; init: RequestInit };

function makeDeps(status = 200, body: any = { ok: true }): AwayDeps & { calls: Call[] } {
  const calls: Call[] = [];
  const deps: any = {
    token: () => 'test-token',
    gatewayUrl: () => 'http://gw.test',
    fetchJson: async (url: string, init: RequestInit) => { calls.push({ url, init }); return { status, body }; },
  };
  deps.calls = calls;
  return deps;
}

async function req(deps: AwayDeps, method: string, path: string, body?: unknown) {
  const app = express();
  app.use(express.json());
  app.use('/api', createAwayRouter(deps));
  const server = app.listen(0);
  const port = (server.address() as any).port;
  try {
    return await new Promise<{ status: number; json: any }>((resolve, reject) => {
      const data = body === undefined ? undefined : JSON.stringify(body);
      const r = http.request({ host: '127.0.0.1', port, path, method,
        headers: data ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } : {} }, (res) => {
        let out = '';
        res.on('data', (c) => (out += c));
        res.on('end', () => resolve({ status: res.statusCode || 0, json: JSON.parse(out || '{}') }));
      });
      r.on('error', reject);
      if (data) r.write(data);
      r.end();
    });
  } finally {
    server.close();
  }
}

test('GET /api/brief/:key forwards any spelling of the key with the gateway bearer', async () => {
  const brief = { ok: true, person_key: 'pat example', headline: 'Pat: the pack', counts: { jobs: 7 } };
  for (const [path, want] of [['/api/brief/pat-example', '/brief/pat-example'],
                              ['/api/brief/Pat%20Example', '/brief/Pat%20Example']]) {
    const deps = makeDeps(200, brief);
    const r = await req(deps, 'GET', path);
    assert.equal(r.status, 200);
    assert.deepEqual(r.json, brief);
    assert.equal(deps.calls[0].url, `http://gw.test${want}`);
    assert.equal(deps.calls[0].init.method, 'GET');
    assert.equal((deps.calls[0].init.headers as any).Authorization, 'Bearer test-token');
  }
});

test('POST /api/brief/:key/seen forwards a POST with no body', async () => {
  const deps = makeDeps(200, { ok: true, person_key: 'pat example', last_seen_by_shaw_at: 1 });
  const r = await req(deps, 'POST', '/api/brief/pat-example/seen', { device: 'x' });
  assert.equal(r.status, 200);
  assert.equal(deps.calls[0].url, 'http://gw.test/brief/pat-example/seen');
  assert.equal(deps.calls[0].init.method, 'POST');
  assert.equal(deps.calls[0].init.body, undefined);
});

test('a gateway 404 (no brief, or no briefs yet) passes through', async () => {
  const deps = makeDeps(404, { ok: false, error: 'person briefs are not available' });
  const r = await req(deps, 'GET', '/api/brief/pat-example');
  assert.equal(r.status, 404);
  assert.deepEqual(r.json, { ok: false, error: 'person briefs are not available' });
});

test('a bad key never reaches the gateway', async () => {
  for (const bad of ['-x', '%2E%2E%2Fetc', 'a%00b', `a${'b'.repeat(128)}`]) {
    const deps = makeDeps();
    assert.equal((await req(deps, 'GET', `/api/brief/${bad}`)).status, 400, bad);
    assert.equal((await req(deps, 'POST', `/api/brief/${bad}/seen`)).status, 400, bad);
    assert.equal(deps.calls.length, 0, bad);
  }
});

test('a snooze on a person id is forwarded', async () => {
  const deps = makeDeps();
  const r = await req(deps, 'POST', '/api/away/tray/act', { item_id: 'person:pat-example', action: 'snooze', until: '1h' });
  assert.equal(r.status, 200);
  assert.deepEqual(JSON.parse(String(deps.calls[0].init.body)),
    { item_id: 'person:pat-example', action: 'snooze', until: '1h' });
});

test('every other act on a person id is refused without calling the gateway (open + snooze only)', async () => {
  for (const action of ['dismiss', 'done', 'less_like_this', 'accept_offer']) {
    const deps = makeDeps();
    const r = await req(deps, 'POST', '/api/away/tray/act', { item_id: 'person:pat-example', action });
    assert.equal(r.status, 400, action);
    assert.equal(r.json.error, 'a person row takes snooze only');
    assert.equal(deps.calls.length, 0, action);
  }
  const deps = makeDeps();        // other types keep every act
  assert.equal((await req(deps, 'POST', '/api/away/tray/act', { item_id: 'card:apr_1', action: 'dismiss' })).status, 200);
});
