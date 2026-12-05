/**
 * Rail gap at turn start (gm msg_725d0287; avatar-dev railreal-1.json): a seat read 'idle' on /api/agents for 1-6 s
 * after its turn began, and state_source never appeared on a row. Two API causes:
 *  - gatewayRowToStatus dropped the gateway's state_source ('hook' when a hook event newer than the sweep set the
 *    state), so no row could say where its state came from;
 *  - the 2.5 s GET /api/agents list cache kept serving a list built from an older gateway snapshot after a fresher one
 *    (the status stream reads the gateway every second) had landed.
 * Run: npx tsx --test src/routes/agents.list-fresh.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';

const { gatewayRowToStatus } = await import('../services/agent-status.js');
const { listCacheServes } = await import('./agents.js');

test('a gateway row keeps its state_source', () => {
  const st = gatewayRowToStatus({ tmux_session: 's1', state: 'working', confidence: 'hook', state_source: 'hook' });
  assert.equal(st?.state_source, 'hook');
  const plain = gatewayRowToStatus({ tmux_session: 's2', state: 'idle', confidence: 1 });
  assert.equal(plain?.state_source, undefined, 'absent stays absent');
});

test('the list cache serves only the gateway snapshot it was built from', () => {
  const hit = { at: 10_000, snapshotAt: 9_500, body: {} };
  assert.equal(listCacheServes(hit, 10_500, 9_500), true, 'same snapshot, inside the TTL');
  assert.equal(listCacheServes(hit, 10_500, 10_400), false, 'a fresher gateway read landed: rebuild');
  assert.equal(listCacheServes(hit, 13_000, 9_500), false, 'past the TTL');
});
