/**
 * /api/auth/*: sign the server back in to Claude from the web. An install admin only; everything else is the
 * gateway's, forwarded with the server bearer. Pure over injected deps and an in-process express app.
 * Run: npx tsx --test src/routes/claude-auth.test.ts
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import http from 'node:http';
import { createClaudeAuthRouter, NOT_ADMIN, type ClaudeAuthDeps } from './claude-auth.js';

type Call = { url: string; init: RequestInit; timeoutMs: number };

const ADMIN = { username: 'operator', role: 'admin', allowedAgents: '*', clientScope: null, trusted: false };
const MEMBER = { username: 'member', role: 'member', allowedAgents: ['gm'], clientScope: null, trusted: true };
const SCOPED_ADMIN = { username: 'client-admin', role: 'admin', allowedAgents: ['gm'], clientScope: null, trusted: true };

function deps(over: Partial<ClaudeAuthDeps> = {}, reply = { status: 200, body: { ok: true } as any }) {
  const calls: Call[] = [];
  const d: any = {
    token: () => 'gw-token',
    gatewayUrl: () => 'http://gw.test',
    principal: () => ADMIN,
    role: () => 'admin',
    fetchJson: async (url: string, init: RequestInit, timeoutMs: number) => { calls.push({ url, init, timeoutMs }); return reply; },
    ...over,
  };
  d.calls = calls;
  return d as ClaudeAuthDeps & { calls: Call[] };
}

async function req(d: ClaudeAuthDeps, method: string, path: string, body?: unknown) {
  const a = express();
  a.use(express.json());
  a.use('/api/auth', createClaudeAuthRouter(d));
  const server = a.listen(0);
  const port = (server.address() as any).port;
  try {
    return await new Promise<{ status: number; json: any }>((resolve, reject) => {
      const data = body === undefined ? undefined : JSON.stringify(body);
      const r = http.request({ host: '127.0.0.1', port, path, method,
        headers: data ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } : {} }, (res) => {
        let out = '';
        res.on('data', (c) => { out += c; });
        res.on('end', () => resolve({ status: res.statusCode || 0, json: out ? JSON.parse(out) : null }));
      });
      r.on('error', reject);
      if (data) r.write(data);
      r.end();
    });
  } finally {
    server.close();
  }
}

test('a member, a scoped admin, a non-admin install role or no identity never reaches the gateway', async () => {
  for (const over of [{ principal: () => MEMBER }, { principal: () => SCOPED_ADMIN }, { role: () => 'member' as const }]) {
    const d = deps(over as any);
    for (const [m, p, b] of [['GET', '/api/auth/status'], ['POST', '/api/auth/start', {}],
                             ['POST', '/api/auth/code', { episode: 'ep_1', code: 'abc' }]] as const) {
      const r = await req(d, m, p, b);
      assert.equal(r.status, 403, `${m} ${p}`);
      assert.deepEqual(r.json, NOT_ADMIN);
    }
    assert.equal(d.calls.length, 0, 'no sign-in starts for a refused caller');
  }
  const none = deps({ principal: () => null });
  assert.equal((await req(none, 'POST', '/api/auth/start', {})).status, 401);
  assert.equal(none.calls.length, 0);
});

test('an install admin is forwarded with the server bearer, the bodies pass through', async () => {
  const d = deps({}, { status: 422, body: { result: 'failed', reason: 'That code was already used or expired.' } });
  const r = await req(d, 'POST', '/api/auth/code', { episode: 'ep_1', code: 'abc#def', extra: 'dropped' });
  assert.equal(r.status, 422);
  assert.deepEqual(r.json, { result: 'failed', reason: 'That code was already used or expired.' });
  const c = d.calls[0];
  assert.equal(c.url, 'http://gw.test/auth/code');
  assert.equal((c.init.headers as any).Authorization, 'Bearer gw-token');
  assert.deepEqual(JSON.parse(String(c.init.body)), { episode: 'ep_1', code: 'abc#def' }, 'only the two fields');
  assert.ok(c.timeoutMs >= 180000, 'the code waits for the sign-in and a real Claude answer');
  await req(d, 'POST', '/api/auth/start', {});
  await req(d, 'GET', '/api/auth/status');
  assert.deepEqual(d.calls.slice(1).map((x) => [x.init.method, new URL(x.url).pathname]),
    [['POST', '/auth/start'], ['GET', '/auth/status']]);
});

test('no token or a gateway that is down is a 502', async () => {
  assert.equal((await req(deps({ token: () => '' }), 'GET', '/api/auth/status')).status, 502);
  const down = deps({ fetchJson: async () => { throw new Error('ECONNREFUSED'); } });
  const r = await req(down, 'POST', '/api/auth/start', {});
  assert.equal(r.status, 502);
  assert.deepEqual(r.json, { ok: false, error: 'gateway unreachable' });
});
