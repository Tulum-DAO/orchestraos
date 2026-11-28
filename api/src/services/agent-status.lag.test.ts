/**
 * Web status lag (Shaw, 2026-10-07: "why does the Quest see status change instantly and the web
 * takes forever?"). gm msg_190daa19 item 2: the API stamped its detector snapshot when the scan
 * FINISHED and busted it only on `newestEvent > at`, so a pane event landing DURING the scan was
 * "older" than the snapshot and ignored until the 15 s TTL.
 *
 * End to end through the REAL module: a fake detector that reads the seat's state at scan START
 * and then takes 1 s (the real one takes 3.8-8.4 s), and a pane event written mid-scan.
 * ORCHESTRA_DIR is read at import time, so it is set BEFORE the dynamic import.
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync, readFileSync } from 'fs';
import { join } from 'path';

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

// The API no longer scans for status itself: it reads the gateway's /agents (the gateway scans, with the same
// event-driven bust), holds that for AGENT_STATUS_GW_TTL_MS (2 s, it absorbs browser polls), and runs its own scan only
// when the gateway is unreachable, at most once per 30 s. So the old "an event mid-scan triggers an API re-scan"
// contract became: a change at the gateway reaches the API within the gateway TTL, never the 15 s scan TTL; and an
// outage cannot turn every poll into a full-fleet scan. Every boundary is faked (statusDeps): no live gateway is read.
test('a status change at the gateway reaches the API within the gateway TTL, not the scan TTL', async () => {
  const m = await import(`./agent-status.js?gw=${Date.now()}`);
  let now = 5_000_000;
  let state = 'working';
  let scans = 0;
  m.statusDeps.readToken = () => 'sample-bearer';
  m.statusDeps.now = () => now;
  m.statusDeps.runScan = async () => { scans++; return null; };
  m.statusDeps.fetch = async (url: string) => {
    assert.ok(url.endsWith('/agents'), url);
    return { ok: true, json: async () => ({ agents: [{ tmux_session: 's1', id: 's1', state, confidence: 1 }] }) };
  };
  m._resetStatusCache();
  assert.equal((await m.getDetectorStates(3000)).get('s1')?.state, 'working');
  state = 'idle';                                           // the Stop event, seen by the gateway
  now += 1_000;                                             // inside the 2 s TTL: the snapshot absorbs the poll
  assert.equal((await m.getDetectorStates(3000)).get('s1')?.state, 'working');
  now += 1_001;                                             // past it: the next poll reads the gateway again
  assert.equal((await m.getDetectorStates(3000)).get('s1')?.state, 'idle');
  assert.equal(scans, 0, 'with the gateway up, the API never scans');
});

test('with the gateway down, the API scans itself, at most once per 30 s', async () => {
  const m = await import(`./agent-status.js?down=${Date.now()}`);
  let now = 9_000_000;
  let scans = 0;
  m.statusDeps.readToken = () => 'sample-bearer';
  m.statusDeps.now = () => now;
  m.statusDeps.fetch = async () => { throw new Error('ECONNREFUSED'); };
  m.statusDeps.runScan = async () => { scans++; return [{ session: 's1', state: 'idle', activity: '' }]; };
  m._resetStatusCache();
  assert.equal((await m.getDetectorStates(3000)).get('s1')?.state, 'idle');
  for (let i = 0; i < 10; i++) { now += 2_500; await m.getDetectorStates(3000); }   // 25 s of polls
  assert.equal(scans, 1, 'an outage cannot recreate the scan load');
  now += 5_001;
  await m.getDetectorStates(3000);
  assert.equal(scans, 2);
});

test('isStale: TTL, a changed event mtime, and a quiet window', async () => {
  const { isStale } = await import('./agent-status.js');
  assert.equal(isStale({ at: 1000, eventMtime: 900 }, 2000, 900), false, 'quiet + fresh');
  assert.equal(isStale({ at: 1000, eventMtime: 900 }, 2000, 1500), true, 'event the scan did not see');
  assert.equal(isStale({ at: 1000, eventMtime: 900 }, 1000 + 15_001, 900), true, 'TTL');
});

test('a scan SLOWER than the TTL is fresh when it finishes: no back-to-back re-scan', async () => {
  // Review of #199: with `at` stamped at scan START, a scan longer than the TTL was stale the
  // moment it finished, so every poll on a slow host started another full-fleet scan.
  const root = testTmpDir('lag-ttl-');
  mkdirSync(join(root, 'scripts'), { recursive: true });
  mkdirSync(join(root, 'state', 'agent-events', 'panes'), { recursive: true });
  const counter = join(root, 'runs');
  writeFileSync(join(root, 'scripts', 'agent-status.py'),
    `import json,time\nopen(${JSON.stringify(counter)},'a').write('x')\ntime.sleep(1.0)\n` +
    `print(json.dumps([{"session":"s1","state":"idle","activity":""}]))\n`);
  process.env.ORCHESTRA_DIR = root;
  process.env.ORCHESTRA_SCRIPTS_DIR = join(root, 'scripts');
  process.env.AGENT_STATUS_TTL_MS = '500';          // the scan (1 s) is SLOWER than the TTL
  const m = await import(`./agent-status.js?ttl=${Date.now()}`);
  m.statusDeps.readToken = () => '';                // no gateway: this is the scan path, never a live gateway
  m.statusDeps.fetch = async () => { throw new Error('no gateway in this test'); };
  await m.getDetectorStates(3000);                   // cold call AWAITS scan #1 (~1 s) to completion
  const runs = () => { try { return readFileSync(counter, 'utf-8').length; } catch { return 0; } };
  const before = runs();
  assert.equal(before, 1, 'the cold call ran the (fake) scan, not a live gateway');
  await m.getDetectorStates();                       // polled straight after it finished
  await sleep(200);
  assert.equal(runs(), before, 'a just-finished scan must not be stale on arrival');
  delete process.env.AGENT_STATUS_TTL_MS;
});
