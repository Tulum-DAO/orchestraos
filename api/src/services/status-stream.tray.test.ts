/**
 * The Now tray's live path: the gateway's GET /agents carries the fleet-wide fingerprint; the status stream sends
 * `event: tray` once per change of its top or count, never on a repeat and never when there is none.
 *
 * Run: npx tsx --test src/services/status-stream.tray.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { join } from 'node:path';
import type { Response } from 'express';

process.env.REALTIME_STATUS_FILE = join(testTmpDir('status-tray-'), 'status.json');
const { addStatusSSEClient, noteTray } = await import('./status-stream.js');
const { parseTrayFingerprint } = await import('./agent-status.js');

function client(): string[] {
  const frames: string[] = [];
  const res = { write: (s: string) => { frames.push(s); return true; }, on: () => res } as unknown as Response;
  addStatusSSEClient(res);
  return frames;
}

const trays = (frames: string[]) => frames.filter((f) => f.startsWith('event: tray\n'))
  .map((f) => JSON.parse(/^data: (.*)$/m.exec(f)![1]));

test('a change of top or count is one `event: tray`; a repeat or a missing fingerprint sends nothing', () => {
  const frames = client();
  const a = { version: 1, top_id: 'card:apr_1', count: 2, card_fold: 0, changed_at: '2026-12-31T19:40:00Z' };
  assert.equal(noteTray(a), true);
  assert.equal(noteTray({ ...a, changed_at: '2026-12-31T19:41:00Z' }), false);    // same top and count
  assert.equal(noteTray(null), false);
  assert.equal(noteTray({ ...a, count: 1 }), true);
  assert.equal(noteTray({ ...a, count: 1, top_id: 'away:task:t1' }), true);
  assert.deepEqual(trays(frames), [a, { ...a, count: 1 }, { ...a, count: 1, top_id: 'away:task:t1' }]);
});

test('a change of the "Cards waiting (N)" number alone is news too (it is off the count; review #1023 r1)', () => {
  const frames = client();
  frames.length = 0;
  const a = { version: 1, top_id: 'card:apr_fold', count: 1, card_fold: 4, changed_at: '2026-12-31T19:50:00Z' };
  assert.equal(noteTray(a), true);
  assert.equal(noteTray({ ...a, changed_at: '2026-12-31T19:51:00Z' }), false);
  assert.equal(noteTray({ ...a, card_fold: 5 }), true);
  assert.deepEqual(trays(frames), [a, { ...a, card_fold: 5 }]);
});

test('an empty tray is news too, and the frame carries only the fingerprint fields', () => {
  const frames = client();
  frames.length = 0;                                  // what it was sent on connect (the last test's fingerprint)
  assert.equal(noteTray({ version: 1, top_id: null, count: 0, changed_at: null, extra: 'x' } as any), true);
  assert.deepEqual(trays(frames), [{ version: 1, top_id: null, count: 0, card_fold: 0, changed_at: null }]);
});

test('the gateway fingerprint is parsed strictly', () => {
  assert.deepEqual(parseTrayFingerprint({ version: 1, top_id: 'card:a', count: 3, card_fold: 7,
    changed_at: '2026-12-31T19:40:00Z' }), { version: 1, top_id: 'card:a', count: 3, card_fold: 7,
    changed_at: '2026-12-31T19:40:00Z' });
  // an older gateway sends no card_fold, and a bad one reads as 0
  assert.deepEqual(parseTrayFingerprint({ top_id: null, count: 0 }),
    { version: 1, top_id: null, count: 0, card_fold: 0, changed_at: null });
  assert.equal(parseTrayFingerprint({ top_id: null, count: 0, card_fold: -2 })!.card_fold, 0);
  assert.equal(parseTrayFingerprint({ top_id: null, count: 0, card_fold: '3' })!.card_fold, 0);
  for (const bad of [null, undefined, 'x', { count: -1, top_id: null }, { count: 1.5, top_id: null },
    { count: 1, top_id: 7 }, { count: '2', top_id: 'a' }]) {
    assert.equal(parseTrayFingerprint(bad), null, JSON.stringify(bad));
  }
});

test('the /agents read keeps the gateway fingerprint for the stream poll (and forgets it when none comes)', async () => {
  const { statusDeps, fetchGatewayStates, gatewayTrayFingerprint } = await import('./agent-status.js');
  const saved = { fetch: statusDeps.fetch, readToken: statusDeps.readToken };
  let tray: unknown = { version: 1, top_id: 'in_motion:dev@1', count: 1, card_fold: 0,
    changed_at: '2026-12-31T19:40:00Z' };
  statusDeps.readToken = () => 'tok';
  statusDeps.fetch = async () => ({ ok: true, json: async () => ({ ok: true, agents: [], as_of: 1, tray }) });
  try {
    await fetchGatewayStates({ includeMenus: false });
    assert.deepEqual(gatewayTrayFingerprint(), tray);
    tray = undefined;
    await fetchGatewayStates({ includeMenus: false });
    assert.equal(gatewayTrayFingerprint(), null);
  } finally {
    statusDeps.fetch = saved.fetch;
    statusDeps.readToken = saved.readToken;
  }
});

test('a client that connects is sent the current fingerprint right away (it refetches the tray on connect)', () => {
  const fp = { version: 1, top_id: 'card:apr_connect', count: 4, card_fold: 0, changed_at: '2026-12-31T20:00:00Z' };
  noteTray(fp);
  const frames = client();
  assert.deepEqual(trays(frames), [fp]);
});

test('the /agents read says the stream listens only when asked, so a plain list read never keeps the peek going', async () => {
  const { statusDeps, fetchGatewayStates } = await import('./agent-status.js');
  const saved = { fetch: statusDeps.fetch, readToken: statusDeps.readToken };
  const sent: any[] = [];
  statusDeps.readToken = () => 'tok';
  statusDeps.fetch = async (_url: string, init?: any) => { sent.push(init?.headers || {}); return { ok: true, json: async () => ({ agents: [] }) }; };
  try {
    await fetchGatewayStates({ includeMenus: false, trayListeners: true });
    await fetchGatewayStates({ includeMenus: false });
    await fetchGatewayStates();
    assert.deepEqual(sent.map((h) => h['X-Tray-Listeners'] ?? null), ['1', null, null]);
    assert.ok(sent.every((h) => h.Authorization === 'Bearer tok'));
  } finally {
    statusDeps.fetch = saved.fetch;
    statusDeps.readToken = saved.readToken;
  }
});
