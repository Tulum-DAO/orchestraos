/**
 * /api/away + /api/presence: the web dashboard's path to the away card (RFC 0002). Pure over an injected
 * fetch; nothing here opens a socket to a real gateway.
 * Run: npx tsx --test src/routes/away.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import http from 'node:http';
import { createAwayRouter, type AwayDeps } from './away.js';

type Call = { url: string; init: RequestInit };

function makeDeps(over: Partial<AwayDeps> = {}): AwayDeps & { calls: Call[] } {
  const calls: Call[] = [];
  const deps: any = {
    token: () => 'test-token',
    gatewayUrl: () => 'http://gw.test',
    fetchJson: async (url: string, init: RequestInit) => { calls.push({ url, init }); return { status: 200, body: { ok: true } }; },
    ...over,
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

test('GET /api/away forwards the anchor with the gateway bearer', async () => {
  const deps = makeDeps();
  const r = await req(deps, 'GET', '/api/away?anchor=screen');
  assert.equal(r.status, 200);
  assert.equal(deps.calls[0].url, 'http://gw.test/away?anchor=screen');
  assert.equal((deps.calls[0].init.headers as any).Authorization, 'Bearer test-token');
});

test('GET /api/away refuses an unknown anchor without calling the gateway', async () => {
  const deps = makeDeps();
  const r = await req(deps, 'GET', '/api/away?anchor=../../x');
  assert.equal(r.status, 400);
  assert.equal(deps.calls.length, 0);
});

test('POST /api/presence forwards only foreground/web/client_id/label: never viewing', async () => {
  const deps = makeDeps();
  await req(deps, 'POST', '/api/presence', { client_id: 'c-1', label: 'Chrome on macOS', viewing: 'gm', surface: 'phone' });
  const sent = JSON.parse(String(deps.calls[0].init.body));
  assert.deepEqual(sent, { foreground: true, surface: 'web', client_id: 'c-1', label: 'Chrome on macOS' });
});

test('upstream status passes through; no token is a 502', async () => {
  const notFound = makeDeps({ fetchJson: async () => ({ status: 404, body: { ok: false } }) });
  assert.equal((await req(notFound, 'GET', '/api/away')).status, 404);
  const noTok = makeDeps({ token: () => '' });
  assert.equal((await req(noTok, 'GET', '/api/away')).status, 502);
  assert.equal(noTok.calls.length, 0);
});

test('GET /api/away?agent= forwards one agent\'s card; without it the fleet card is asked exactly as before', async () => {
  const deps = makeDeps();
  await req(deps, 'GET', '/api/away?agent=pm-intentmagic');
  assert.equal(deps.calls[0].url, 'http://gw.test/away?anchor=action&agent=pm-intentmagic');
  await req(deps, 'GET', '/api/away');
  assert.equal(deps.calls[1].url, 'http://gw.test/away?anchor=action');
});

test('GET /api/away refuses an agent that is not an agent id, without calling the gateway', async () => {
  const deps = makeDeps();
  for (const bad of ['../x', 'a%26anchor%3Dscreen', '', '-lead']) {
    const r = await req(deps, 'GET', `/api/away?agent=${bad}`);
    assert.equal(r.status, 400, bad);
  }
  const twice = await req(deps, 'GET', '/api/away?agent=a&agent=b');
  assert.equal(twice.status, 400, 'two agents');
  assert.equal(deps.calls.length, 0);
});

// ---- Shaw rule 2 (12-02, gm msg_c42ae0dc): since= rides through to the gateway, which builds the card ----------

test('GET /api/away forwards since; a malformed or repeated since is refused without calling the gateway', async () => {
  const deps = makeDeps();
  const since = '2026-12-02T21:00:00Z';
  await req(deps, 'GET', `/api/away?agent=gm&since=${encodeURIComponent(since)}`);
  assert.equal(deps.calls[0].url, `http://gw.test/away?anchor=action&agent=gm&since=${encodeURIComponent(since)}`);
  for (const bad of ['yesterday', 'x'.repeat(70), '2026-12-02T21:00:00']) {   // unzoned: refused
    assert.equal((await req(deps, 'GET', `/api/away?agent=gm&since=${bad}`)).status, 400, bad);
  }
  assert.equal((await req(deps, 'GET', `/api/away?since=${since}&since=${since}`)).status, 400);
  assert.equal(deps.calls.length, 1);
});

// ---- the Now tray (contract now-tray v1.4): thin forwarders, the gateway builds and holds everything ------------

test('GET /api/away/tray forwards the scope; a bad agent is refused without calling the gateway', async () => {
  const deps = makeDeps();
  await req(deps, 'GET', '/api/away/tray');
  await req(deps, 'GET', '/api/away/tray?agent=pm-intentmagic');
  assert.deepEqual(deps.calls.map((c) => c.url), ['http://gw.test/away/tray', 'http://gw.test/away/tray?agent=pm-intentmagic']);
  assert.equal((deps.calls[0].init.headers as any).Authorization, 'Bearer test-token');
  for (const bad of ['../x', '-lead']) assert.equal((await req(deps, 'GET', `/api/away/tray?agent=${bad}`)).status, 400);
  assert.equal(deps.calls.length, 2);
});

test('GET and POST /api/away/look: only the reason rides, as the web surface, never a device', async () => {
  const deps = makeDeps();
  await req(deps, 'GET', '/api/away/look');
  assert.equal(deps.calls[0].url, 'http://gw.test/away/look');
  await req(deps, 'POST', '/api/away/look', { reason: 'send', device: '42:Forged', last_look: '2020-01-01T00:00:00Z' });
  assert.equal(deps.calls[1].url, 'http://gw.test/away/look');
  assert.equal(deps.calls[1].init.method, 'POST');
  assert.deepEqual(JSON.parse(String(deps.calls[1].init.body)), { reason: 'send' });
  assert.equal((deps.calls[1].init.headers as any)['X-Surface'], 'web');
  await req(deps, 'POST', '/api/away/look', {});
  assert.deepEqual(JSON.parse(String(deps.calls[2].init.body)), { reason: 'foreground' });
  assert.equal((await req(deps, 'POST', '/api/away/look', { reason: 'peek' })).status, 400);
  assert.equal(deps.calls.length, 3);
});

test('POST /api/away/tray/act forwards item_id, action, until and reason only', async () => {
  const deps = makeDeps();
  await req(deps, 'POST', '/api/away/tray/act', { item_id: 'card:apr_1', action: 'snooze', until: 'tonight', device: 'x', by: 'y' });
  assert.equal(deps.calls[0].url, 'http://gw.test/away/tray/act');
  assert.deepEqual(JSON.parse(String(deps.calls[0].init.body)), { item_id: 'card:apr_1', action: 'snooze', until: 'tonight' });
  await req(deps, 'POST', '/api/away/tray/act', { item_id: 'obligation:obl_7', action: 'dismiss', reason: 'not_mine' });
  assert.deepEqual(JSON.parse(String(deps.calls[1].init.body)), { item_id: 'obligation:obl_7', action: 'dismiss', reason: 'not_mine' });
  for (const bad of [{ item_id: 'card:a', action: 'explode' }, { item_id: '../x', action: 'done' }, { action: 'done' }]) {
    assert.equal((await req(deps, 'POST', '/api/away/tray/act', bad)).status, 400, JSON.stringify(bad));
  }
  assert.equal(deps.calls.length, 2);
  // every Python ITEM_TYPES prefix passes here; the gateway answers an act on the card fold as gone (review #1023 r1)
  await req(deps, 'POST', '/api/away/tray/act', { item_id: 'card_fold:waiting', action: 'dismiss' });
  assert.deepEqual(JSON.parse(String(deps.calls[2].init.body)), { item_id: 'card_fold:waiting', action: 'dismiss' });
});

test('the person list and the backlog forward; their bad params never reach the gateway', async () => {
  const deps = makeDeps();
  await req(deps, 'GET', '/api/away/tray/person/p_ana');
  await req(deps, 'GET', '/api/away/tray/backlog?offset=5&limit=5');
  await req(deps, 'GET', '/api/away/tray/backlog');
  assert.deepEqual(deps.calls.map((c) => c.url), [
    'http://gw.test/away/tray/person/p_ana', 'http://gw.test/away/tray/backlog?offset=5&limit=5',
    'http://gw.test/away/tray/backlog']);
  assert.equal((await req(deps, 'GET', '/api/away/tray/person/-x')).status, 400);
  assert.equal((await req(deps, 'GET', '/api/away/tray/backlog?limit=-1')).status, 400);
  assert.equal(deps.calls.length, 3);
});

test('a tray forwarder passes the gateway status through and is a 502 with no token', async () => {
  const forbidden = makeDeps({ fetchJson: async () => ({ status: 403, body: { ok: false, needed_scope: 'message' } }) });
  const r = await req(forbidden, 'POST', '/api/away/tray/act', { item_id: 'card:a', action: 'accept_offer' });
  assert.equal(r.status, 403);
  assert.equal(r.json.needed_scope, 'message');
  const noTok = makeDeps({ token: () => '' });
  assert.equal((await req(noTok, 'GET', '/api/away/tray')).status, 502);
  assert.equal(noTok.calls.length, 0);
});
