/**
 * Arturo routes: the fleet bearer only for an admin (ARTURO-V3 P0.1, R18, item 2).
 *
 * Every /api/arturo route forwards to the gateway with the gateway's own bearer, and the gateway runs a text turn as
 * principal "fleet": Arturo's full tool list (agents, messages, a shell through run_command). So whoever can call
 * /api/arturo/text gets those tools. Behind an authenticating proxy (ORCHESTRA_API_TRUST_IDENTITY_HEADERS=1, the only
 * mode in which the API knows who is calling), only its admin may reach a route that carries the bearer into a turn
 * or a thread. Fail closed: a route not named as open below is admin-only, so a new route starts closed.
 * Open to anyone the dashboard lets in: the voice, avatar and name settings, /health, /client-log (they gate their own
 * install-wide writes). SYNTHETIC principals only; nothing here opens a socket to a real gateway.
 *
 * Run from api/:
 *   ORCHESTRA_CONFIG=../orchestra.example.toml npx tsx --test src/routes/arturo.access.test.ts
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import http from 'node:http';
import { createArturoRouter, type ArturoDeps } from './arturo.js';

process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS = '1';

const ADMIN = { 'x-orchestra-user': 'owner-a', 'x-orchestra-role': 'admin' };
const PARTNER = { 'x-orchestra-user': 'partner-b', 'x-orchestra-role': 'partner', 'x-orchestra-client': 'client-b' };
const NO_ROLE = { 'x-orchestra-user': 'someone-c' };

function makeDeps(): ArturoDeps & { urls: string[] } {
  const urls: string[] = [];
  const stream = async (url: string) => {
    urls.push(url);
    return { status: 200, contentType: 'application/json', body: null, json: async () => ({ ok: true }) };
  };
  const deps: any = {
    enabled: () => true,
    token: () => 'test-token',
    fetchJson: async (url: string) => { urls.push(url); return { status: 200, body: { ok: true, turns: [], threads: [] } }; },
    forwardStream: async (url: string) => { urls.push(url); return { status: 200, body: { ok: true, text: '' } }; },
    pipeStream: stream,
    // isAdmin and installRole are NOT injected: the real principal checks decide.
  };
  deps.urls = urls;
  return deps;
}

async function call(deps: ArturoDeps, method: string, path: string, who: Record<string, string> | null, body?: unknown) {
  const app = express();
  app.use(express.json());
  app.use('/api/arturo', createArturoRouter(deps));
  const server = app.listen(0);
  const port = (server.address() as any).port;
  try {
    return await new Promise<{ status: number; json: any }>((resolve, reject) => {
      const payload = body === undefined ? '' : JSON.stringify(body);
      const headers: Record<string, string | number> = { ...(who || {}) };
      if (payload) { headers['Content-Type'] = 'application/json'; headers['Content-Length'] = Buffer.byteLength(payload); }
      if (path.endsWith('/transcribe')) headers['Content-Type'] = 'multipart/form-data; boundary=x';
      const req = http.request({ host: '127.0.0.1', port, path, method, headers }, (res) => {
        let data = '';
        res.on('data', (c) => (data += c));
        res.on('end', () => { let json: any = {}; try { json = JSON.parse(data || '{}'); } catch { json = { raw: data }; } resolve({ status: res.statusCode || 0, json }); });
      });
      req.on('error', reject);
      req.end(payload || undefined);
    });
  } finally {
    server.close();
  }
}

// Every route that carries the fleet bearer into a turn, a thread, or a job.
const FLEET_ROUTES: [string, string, unknown?][] = [
  ['POST', '/api/arturo/text', { text: 'hi', conversation_id: 'c1' }],
  ['POST', '/api/arturo/text/stream', { text: 'hi', conversation_id: 'c1' }],
  ['POST', '/api/arturo/text/prewarm', { conversation_id: 'c1' }],
  ['POST', '/api/arturo/transcribe'],
  ['GET', '/api/arturo/threads'],
  ['GET', '/api/arturo/threads/c1'],
  ['PATCH', '/api/arturo/threads/c1', { title: 't' }],
  ['DELETE', '/api/arturo/threads/c1'],
  ['POST', '/api/arturo/threads/c1/jobs/job_abcdef/cancel'],
  ['POST', '/api/arturo/threads/c1/cards/abcdef12/dismiss'],
];

for (const [method, path, body] of FLEET_ROUTES) {
  test(`${method} ${path}: a partner gets 403 and the gateway is never called`, async () => {
    const deps = makeDeps();
    const r = await call(deps, method, path, PARTNER, body);
    assert.equal(r.status, 403, JSON.stringify(r.json));
    assert.deepEqual(deps.urls, []);
  });
  test(`${method} ${path}: a caller with no role gets 403 (absent role is never admin)`, async () => {
    const deps = makeDeps();
    const r = await call(deps, method, path, NO_ROLE, body);
    assert.equal(r.status, 403);
    assert.deepEqual(deps.urls, []);
  });
  test(`${method} ${path}: no identity at all gets 401`, async () => {
    const deps = makeDeps();
    const r = await call(deps, method, path, null, body);
    assert.equal(r.status, 401);
    assert.deepEqual(deps.urls, []);
  });
}

test('the admin still reaches the gateway on a turn and a thread read', async () => {
  const deps = makeDeps();
  assert.equal((await call(deps, 'POST', '/api/arturo/text', ADMIN, { text: 'hi', conversation_id: 'c1' })).status, 200);
  assert.equal((await call(deps, 'GET', '/api/arturo/threads', ADMIN)).status, 200);
  assert.equal(deps.urls.length, 2);
});

test('an unknown route under /api/arturo is closed to a partner (fail closed), not passed to a later handler', async () => {
  const deps = makeDeps();
  const r = await call(deps, 'GET', '/api/arturo/some-future-route', PARTNER);
  assert.equal(r.status, 403);
});

test('the open settings stay open to a partner', async () => {
  const deps = makeDeps();
  for (const path of ['/api/arturo/ptt/vendor', '/api/arturo/ptt/voices?vendor=openai', '/api/arturo/ptt/voice?vendor=openai',
    '/api/arturo/avatars', '/api/arturo/avatar?agent=dev-a', '/api/arturo/name', '/api/arturo/health']) {
    const r = await call(deps, 'GET', path, PARTNER);
    assert.notEqual(r.status, 403, path);
    assert.notEqual(r.status, 401, path);
  }
  assert.equal((await call(deps, 'POST', '/api/arturo/client-log', PARTNER, { stage: 's' })).status, 204);
});
