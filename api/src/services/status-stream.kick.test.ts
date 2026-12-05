/**
 * An answered menu reaches every open page on the next status event, not on the next 1 s poll tick: noteMenuAnswered
 * kicks one immediate gateway poll, and that tick's `status` event carries has_pending_menu:false (gm msg_7d006398,
 * replaces #745's separate `event: menu`). Same event the clients already read; no new contract.
 *
 * The REAL stream poller against a fake gateway. The poll interval is set far out so only the first tick and kicks
 * run. ORCHESTRA_DIR points at a temp dir and the global fetch is stubbed before import: the poller's needs-you counts
 * read the data dir and the gateway's /questionnaires, and a test must never read the live ones.
 * Run: npx tsx --test src/services/status-stream.kick.test.ts   (from api/)
 */
import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { join } from 'node:path';
import { writeFileSync } from 'node:fs';
import type { Response } from 'express';
import { testTmpDir } from '../lib/testTmp.js';

const dir = testTmpDir('status-kick-');
process.env.ORCHESTRA_DIR = dir;
process.env.REALTIME_STATUS_FILE = join(dir, 'status.json');
writeFileSync(join(dir, 'status.json'), '{}');
process.env.STATUS_GATEWAY_POLL_MS = '600000';
process.env.AGENT_STATUS_GW_TTL_MS = '1';
globalThis.fetch = (async () => new Response('{}', { status: 200 })) as typeof fetch;

const status = await import('./agent-status.js');
const stream = await import('./status-stream.js');

const MENU = { kind: 'options', question: 'Ship it?', options: [{ n: '1', label: 'Yes' }, { n: '2', label: 'No' }] };
const flagged = true;                     // the gateway's sweep still flags s1's menu after the answer
let screenAnswered = false;
status.statusDeps.readToken = () => 'sample-bearer';
status.statusDeps.fetch = async (url: string) => {
  if (url.endsWith('/agents')) {
    return { ok: true, json: async () => ({ agents: [
      { tmux_session: 's1', id: 's1', state: 'waiting', confidence: 1, ...(flagged ? { has_pending_menu: true } : {}) },
    ] }) };
  }
  // The screen: the question is there until it is answered (the gateway's flag lags; the screen does not).
  return { ok: true, json: async () => ({ ok: true, pending_menu: screenAnswered ? null : MENU }) };
};

const frames: string[] = [];
const res = { write: (s: string) => { frames.push(s); return true; }, on: () => res } as unknown as Response;
const statusFrames = () => frames.filter((f) => f.startsWith('event: status\n'))
  .map((f) => JSON.parse(/^data: (.*)$/m.exec(f)![1]) as { seat: string; has_pending_menu?: boolean });
const until = async (ok: () => boolean, ms: number) => {
  const end = Date.now() + ms;
  while (!ok() && Date.now() < end) await new Promise((r) => setTimeout(r, 5));
  return ok();
};

after(() => stream.stopStatusStream());

test('an answer sends has_pending_menu:false at once, not on the next poll tick', async () => {
  stream.initStatusStream();
  stream.addStatusSSEClient(res);
  assert.ok(await until(() => statusFrames().some((e) => e.seat === 's1' && e.has_pending_menu === true), 2000),
    'first tick: the seat is listed with its menu');
  const before = statusFrames().length;
  // The gateway still flags the menu (its sweep has not run again); the answer alone must clear it.
  screenAnswered = true;
  status.noteMenuAnswered('s1');
  const sent = await until(() => statusFrames().slice(before).some((e) => e.seat === 's1' && e.has_pending_menu === false), 500);
  assert.ok(sent, 'the answered menu went out within 500 ms, with the next tick 10 minutes away');
});

test('an answer while a tick is reading the screen goes out on that same tick', async () => {
  // A seat first seen on this tick has no screen read cached, so the tick reads /agents (menu flagged, no answer yet)
  // and then waits on its screen. The answer lands in that wait, and the kick finds a tick in flight. That tick must
  // carry the answer itself: the next interval is 10 minutes away here.
  const answered = new Set<string>();
  let release: () => void = () => {};
  let blocked = false;
  const real = status.statusDeps.fetch;
  status.statusDeps.fetch = async (url: string) => {
    if (url.endsWith('/agents')) {
      return { ok: true, json: async () => ({ agents: [
        { tmux_session: 's3', id: 's3', state: 'waiting', confidence: 1, has_pending_menu: true }] }) };
    }
    if (!blocked) { blocked = true; await new Promise<void>((r) => { release = r; }); }
    return { ok: true, json: async () => ({ ok: true, pending_menu: answered.has('s3') ? null : MENU }) };
  };
  try {
    await new Promise((r) => setTimeout(r, 100));  // no tick in flight
    status.noteMenuAnswered('zz');               // a tick that reads /agents, then waits on s3's screen
    assert.ok(await until(() => blocked, 2000), 'the tick is reading the screen');
    const before = statusFrames().length;
    answered.add('s3');
    status.noteMenuAnswered('s3');               // lands while that tick is in flight
    release();
    const sent = await until(() => statusFrames().slice(before).some((e) => e.seat === 's3' && e.has_pending_menu === false), 500);
    assert.ok(sent, 'the tick in flight carried the answer');
  } finally {
    status.statusDeps.fetch = real;
  }
});

test('a screen that has not redrawn yet right after the answer does not bring the menu back', async () => {
  // Claude Code redraws a few tens of ms after the key; the kick reads the screen in that gap (Claude gate on
  // 6e107c4d). That read still shows the answered prompt: it must not be cached as the seat's menu.
  const real = status.statusDeps.fetch;
  status.statusDeps.fetch = async (url: string) => {
    if (url.endsWith('/agents')) {
      return { ok: true, json: async () => ({ agents: [
        { tmux_session: 's4', id: 's4', state: 'waiting', confidence: 1, has_pending_menu: true }] }) };
    }
    return { ok: true, json: async () => ({ ok: true, pending_menu: MENU }) };   // never redrawn in this test
  };
  try {
    await new Promise((r) => setTimeout(r, 100));
    status.noteMenuAnswered('zz');               // a kick to list s4 with its menu
    assert.ok(await until(() => statusFrames().some((e) => e.seat === 's4' && e.has_pending_menu === true), 2000));
    await new Promise((r) => setTimeout(r, 100));
    const before = statusFrames().length;
    status.noteMenuAnswered('s4');
    assert.ok(await until(() => statusFrames().slice(before).some((e) => e.seat === 's4' && e.has_pending_menu === false), 500),
      'the answer went out');
    await new Promise((r) => setTimeout(r, 100));
    status.noteMenuAnswered('zz');               // another tick soon after: the stale read must not return
    await new Promise((r) => setTimeout(r, 200));
    const s4 = statusFrames().slice(before).filter((e) => e.seat === 's4');
    assert.equal(s4[s4.length - 1].has_pending_menu, false, 'the answered menu stays gone');
  } finally {
    status.statusDeps.fetch = real;
  }
});

test('no stream running: an answer polls nothing', async () => {
  stream.stopStatusStream();
  let calls = 0;
  const real = status.statusDeps.fetch;
  status.statusDeps.fetch = async (url: string) => { calls += 1; return real(url); };
  try {
    status.noteMenuAnswered('s1');
    await new Promise((r) => setTimeout(r, 50));
    assert.equal(calls, 0);
  } finally {
    status.statusDeps.fetch = real;
  }
});
