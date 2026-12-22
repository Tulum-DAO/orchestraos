/**
 * /api/devices: the owner's device list, "pair this phone as admin" and Revoke (routes/devices.ts). Owner only (an
 * unscoped principal AND installRole admin): anyone else is refused and the core (scripts/device_pair.py) never
 * runs. The person's acts always carry the HTTP peer to the core, which refuses any agent.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import http from 'node:http';
import { createDevicesRouter, personArgs, NOT_OWNER, type DevicesDeps } from './devices.js';

const ADMIN = { username: 'operator', role: 'admin', allowedAgents: '*', clientScope: null, trusted: false };
const MEMBER = { username: 'member', role: 'member', allowedAgents: ['gm'], clientScope: null, trusted: true };
const SCOPED_ADMIN = { username: 'client-admin', role: 'admin', allowedAgents: '*', clientScope: 'acme', trusted: true };

function deps(over: Partial<DevicesDeps> = {}, verdict: Record<string, unknown> = { ok: true, status: 200 }) {
  const runs: string[][] = [];
  const d: any = {
    principal: () => ADMIN,
    role: () => 'admin',
    run: async (args: string[]) => { runs.push(args); return verdict; },
    ...over,
  };
  d.runs = runs;
  return d as DevicesDeps & { runs: string[][] };
}

async function req(d: DevicesDeps, method: string, path: string) {
  const a = express();
  a.use(express.json());
  a.use('/api/devices', createDevicesRouter(d));
  const server = a.listen(0);
  const port = (server.address() as any).port;
  try {
    return await new Promise<{ status: number; json: any; headers: http.IncomingHttpHeaders }>((resolve, reject) => {
      const r = http.request({ host: '127.0.0.1', port, path, method }, (res) => {
        let out = '';
        res.on('data', (c) => { out += c; });
        res.on('end', () => resolve({ status: res.statusCode || 0, json: out ? JSON.parse(out) : null, headers: res.headers }));
      });
      r.on('error', reject);
      r.end();
    });
  } finally {
    server.close();
  }
}

test('only the owner reaches the core: member, client-scoped admin, a member role and no login are refused', async () => {
  for (const [who, role] of [[MEMBER, 'admin'], [SCOPED_ADMIN, 'admin'], [ADMIN, 'member']] as const) {
    const d = deps({ principal: () => who as any, role: () => role as any });
    for (const [m, p] of [['GET', '/api/devices'], ['POST', '/api/devices/pair-code'], ['POST', '/api/devices/0123456789abcdef/revoke']]) {
      const r = await req(d, m, p);
      assert.equal(r.status, 403, `${who.username}/${role} ${m} ${p}`);
      assert.deepEqual(r.json, NOT_OWNER);
    }
    assert.equal(d.runs.length, 0, 'the core never ran');
  }
  const none = deps({ principal: () => null });
  assert.equal((await req(none, 'POST', '/api/devices/pair-code')).status, 401);
  assert.equal(none.runs.length, 0);
});

test('pair-code passes the login and the HTTP peer to the core and its verdict through, never cached', async () => {
  const d = deps({}, { ok: true, status: 200, pair_token: 'orc1_x', expires_at: 'z', label: 'shaw-iphone', scopes: ['read'] });
  const r = await req(d, 'POST', '/api/devices/pair-code');
  assert.equal(r.status, 200);
  assert.deepEqual(r.json, { ok: true, pair_token: 'orc1_x', expires_at: 'z', label: 'shaw-iphone', scopes: ['read'] });
  assert.equal(r.headers['cache-control'], 'no-store');
  const args = d.runs[0];
  assert.equal(args[0], 'admin-code');
  assert.ok(args.includes('--login=operator'));
  const peer = args[args.indexOf('--peer') + 1];
  assert.match(peer, /^(127\.0\.0\.1|::ffff:127\.0\.0\.1|::1)\|\d+\|\d+$/, 'the socket peer, so the core can see who calls');
});

test("the core's refusals keep their status: 403 an agent, 409 a live phone", async () => {
  for (const status of [403, 409, 502]) {
    const r = await req(deps({}, { ok: false, status, error: 'x' }), 'POST', '/api/devices/pair-code');
    assert.equal(r.status, status);
    assert.deepEqual(r.json, { ok: false, error: 'x' });
  }
});

test('revoke takes only a device id shape and carries the peer; the list is a plain read', async () => {
  const d = deps();
  assert.equal((await req(d, 'POST', '/api/devices/..%2F..%2Fx/revoke')).status, 404);
  assert.equal(d.runs.length, 0);
  await req(d, 'POST', '/api/devices/0123456789abcdef/revoke');
  assert.deepEqual(d.runs[0].slice(0, 3), ['revoke', '--id', '0123456789abcdef']);
  assert.ok(d.runs[0].includes('--peer'));
  await req(d, 'GET', '/api/devices');
  assert.deepEqual(d.runs[1], ['list']);
});

test('personArgs: a missing socket is "unknown" (never a person) and a login starting with "-" stays a value', () => {
  assert.deepEqual(personArgs('-x', {}), ['--login=-x', '--peer', 'unknown']);
  assert.deepEqual(personArgs('o', { peer: '1.2.3.4|5|6', forwardedPeer: '7.7.7.7|1|2', forwardedFor: '8.8.8.8' }),
    ['--login=o', '--peer', '1.2.3.4|5|6', '--forwarded-peer', '7.7.7.7|1|2', '--forwarded-for', '8.8.8.8']);
});
