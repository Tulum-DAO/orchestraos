/**
 * /api/agents carries the pending menu (gm 2026-11-22: rows said has_pending_menu true with pending_menu null, so a
 * question the 1 s status stream missed was nowhere; the operator waited 19 minutes on one). And the cost is bounded: menus the
 * stream poller already read are shared, the stream path itself never reads a screen, and the list path reads a
 * flagged seat's screen at most once per MENU_SHARE_TTL_MS however often /api/agents is polled.
 *
 * Through the REAL module with a fake gateway that counts every call. AGENT_STATUS_GW_TTL_MS is read at import, so it
 * is set before the import: every list poll then refreshes from the gateway, the worst case for menu reads.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';

process.env.AGENT_STATUS_GW_TTL_MS = '1';
const m = await import(`./agent-status.js?t=${Date.now()}`);

const MENU = { kind: 'options', question: 'Ship it?', options: [{ n: '1', label: 'Yes' }, { n: '2', label: 'No' }] };
const calls = { agents: 0, screens: [] as string[] };
let now = 1_000_000;
let screenMenu: unknown = MENU;

m.statusDeps.readToken = () => 'sample-bearer';
m.statusDeps.now = () => now;
m.statusDeps.fetch = async (url: string) => {
  if (url.endsWith('/agents')) {
    calls.agents++;
    return { ok: true, json: async () => ({ agents: [
      { tmux_session: 's1', id: 's1', state: 'waiting', confidence: 1, has_pending_menu: true },
      { tmux_session: 's2', id: 's2', state: 'working', confidence: 1 },
    ] }) };
  }
  const s = /session=([^&]+)/.exec(url)?.[1] ?? '?';
  calls.screens.push(s);
  return { ok: true, json: async () => ({ ok: true, session: s, pending_menu: s === 's1' ? screenMenu : null }) };
};
const reset = () => { m._resetStatusCache(); calls.agents = 0; calls.screens = []; screenMenu = MENU; };

test('the list carries the flagged seat\'s menu; an unflagged seat\'s screen is never read', async () => {
  reset();
  const map = await m.getDetectorStates(5000);
  assert.deepEqual(map.get('s1')?.pending_menu, MENU);
  assert.equal(map.get('s2')?.pending_menu, undefined);
  assert.deepEqual(calls.screens, ['s1']);
});

test('cost: 20 list polls over 8 s read the screen once; past the share TTL, once more', async () => {
  reset();
  for (let i = 0; i < 20; i++) { now += 400; await m.getDetectorStates(5000); }
  assert.equal(calls.agents, 20, 'each poll refreshed (the worst case)');
  assert.deepEqual(calls.screens, ['s1'], 'one screen read for 20 polls');
  now += 10_001;
  const map = await m.getDetectorStates(5000);
  assert.deepEqual(calls.screens, ['s1', 's1']);
  assert.deepEqual(map.get('s1')?.pending_menu, MENU);
});

test('the 1 s stream path reads no screen: it reuses a fresh shared menu, and attaches none once that is stale', async () => {
  reset();
  await m.getDetectorStates(5000);                       // the list (or the stream's own menu pass) read it once
  calls.screens = [];
  now += 1_000;
  let map = await m.fetchGatewayStates({ includeMenus: false });
  assert.deepEqual(map.get('s1')?.pending_menu, MENU, 'fresh: shared');
  assert.deepEqual((await m.getDetectorStates(0)).get('s1')?.pending_menu, MENU, 'and the list cache it wrote keeps it');
  now += 10_001;
  map = await m.fetchGatewayStates({ includeMenus: false });
  assert.equal(map.get('s1')?.pending_menu, undefined, 'stale: never an old question');
  assert.deepEqual(calls.screens, [], 'no screen read on the stream path');
});

test('the stream\'s own menu reads are shared with the list', async () => {
  reset();
  const got = await m.fetchGatewayMenus(['s1']);
  assert.deepEqual(got.get('s1'), MENU);
  calls.screens = [];
  now += 2_000;
  assert.deepEqual((await m.getDetectorStates(5000)).get('s1')?.pending_menu, MENU);
  assert.deepEqual(calls.screens, [], 'the list reused the stream\'s read');
});

test('a flagged seat whose screen shows no menu: none attached, and not re-read inside the TTL', async () => {
  reset();
  screenMenu = null;
  await m.getDetectorStates(5000);
  now += 3_000;
  const map = await m.getDetectorStates(5000);
  assert.equal(map.get('s1')?.pending_menu, undefined);
  assert.deepEqual(calls.screens, ['s1']);
});
