/**
 * /api/auth/*: sign the server back in to Claude from the web. An install admin only; everything else is the
 * gateway's, forwarded with the server bearer. Pure over injected deps and an in-process express app.
 * Run: npx tsx --test src/routes/claude-auth.test.ts
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import http from 'node:http';
import { readFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createClaudeAuthRouter, NOT_ADMIN, type ClaudeAuthDeps } from './claude-auth.js';
import { claudeAuthRow } from './unified-approvals.js';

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

async function req(d: ClaudeAuthDeps, method: string, path: string, body?: unknown, raw?: string) {
  const a = express();
  a.use('/api/auth', createClaudeAuthRouter(d));       // as server.ts: BEFORE the global JSON parser
  a.use(express.json());
  const errors: string[] = [];
  a.use((err: any, _q: any, r: any, _n: any) => { errors.push(String(err?.message ?? err)); r.status(400).json({}); });
  const server = a.listen(0);
  const port = (server.address() as any).port;
  try {
    return await new Promise<{ status: number; json: any; errors: string[] }>((resolve, reject) => {
      const data = raw !== undefined ? raw : body === undefined ? undefined : JSON.stringify(body);
      const r = http.request({ host: '127.0.0.1', port, path, method,
        headers: data ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } : {} }, (res) => {
        let out = '';
        res.on('data', (c) => { out += c; });
        res.on('end', () => resolve({ status: res.statusCode || 0, json: out ? JSON.parse(out) : null, errors } as any));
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

test('a malformed code body never reaches a JSON parser error (which would quote the code into the log)', async () => {
  const d = deps();
  const r: any = await req(d, 'POST', '/api/auth/code', undefined, '{"episode":"ep_1","code":"SECRET-CODE-abc#');
  assert.equal(r.status, 422);
  assert.deepEqual(r.json, { result: 'failed', reason: 'Send the episode and the code.' });
  assert.deepEqual(r.errors, [], 'no parser error raised, so nothing for the default handler to print');
  assert.equal(d.calls.length, 0);
  const member: any = await req(deps({ principal: () => MEMBER } as any), 'POST', '/api/auth/code', undefined, '{bad');
  assert.equal(member.status, 403, 'the admin check comes before the body is read');
});

test('server.ts mounts /api/auth before the global JSON parser (its parse error would quote the code)', () => {
  const server = readFileSync(join(dirname(fileURLToPath(import.meta.url)), '..', 'server.ts'), 'utf8');
  const mount = server.indexOf("app.use('/api/auth', createClaudeAuthRouter())");
  const json = server.indexOf('app.use(express.json(');
  assert.ok(mount > 0 && json > 0 && mount < json, `mount ${mount} json ${json}`);
});

test('the web feed serves a sign-in card with nothing to tap, its spec from known keys only', () => {
  const row: any = { id: 'apr_1', kind: 'claude_auth', options: ['Sign in'],
    menu: { claude_auth: { phase: 'outage', state: 'expired', refresh_expires_at: 'z', episode: null, extra: 'x' } } };
  const out: any = claudeAuthRow(row);
  assert.deepEqual(out.options, []);
  assert.deepEqual(out.menu, { options: [], claude_auth: { phase: 'outage', state: 'expired', refresh_expires_at: 'z', episode: null } });
  assert.deepEqual((claudeAuthRow({ ...row, menu: null }) as any).menu, { options: [], read_only: true });
  const other: any = { id: 'apr_2', kind: null, options: ['Yes'], menu: null };
  assert.equal(claudeAuthRow(other), other);
});

test('the dashboard proxy waits longer than the API for the sign-in (never a 502 for a code still landing)', () => {
  const proxy = readFileSync(join(dirname(fileURLToPath(import.meta.url)), '..', '..', '..', 'dashboard-proxy.js'), 'utf8');
  const code = Number(proxy.match(/AUTH_CODE_PROXY_TIMEOUT_MS=(\d+)/)?.[1]);
  const start = Number(proxy.match(/AUTH_START_PROXY_TIMEOUT_MS=(\d+)/)?.[1]);
  assert.ok(code > 200000 && start > 45000, `${code} ${start}`);
  assert.match(proxy, /isAuthCode\(req\)\?AUTH_CODE_PROXY_TIMEOUT_MS:isAuthStart\(req\)\?AUTH_START_PROXY_TIMEOUT_MS:undefined\)/);
});
