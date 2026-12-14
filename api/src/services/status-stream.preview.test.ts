/**
 * Seat rows on the status stream carry last_preview (avatar-dev msg_3b84c94f): the rail's second line updates when a
 * reply lands, not on the 30 s list poll. The stream only READS the preview source; a seat whose status moved (or that
 * is working) is handed to the source's background refresh, and the new line goes out on a later tick because the
 * preview is part of the event fingerprint.
 *
 * The REAL stream poller against a fake gateway and a fake preview source; ticks are kicked by hand.
 * Run: npx tsx --test src/services/status-stream.preview.test.ts   (from api/)
 */
import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { join } from 'node:path';
import { writeFileSync } from 'node:fs';
import type { Response } from 'express';
import { testTmpDir } from '../lib/testTmp.js';

const dir = testTmpDir('status-preview-');
process.env.ORCHESTRA_DIR = dir;
process.env.REALTIME_STATUS_FILE = join(dir, 'status.json');
writeFileSync(join(dir, 'status.json'), '{}');
process.env.STATUS_GATEWAY_POLL_MS = '600000';
process.env.AGENT_STATUS_GW_TTL_MS = '1';
globalThis.fetch = (async () => new Response('{}', { status: 200 })) as typeof fetch;

const status = await import('./agent-status.js');
const stream = await import('./status-stream.js');

let state = 'working';
let noId = false;
status.statusDeps.readToken = () => 'sample-bearer';
status.statusDeps.fetch = async (url: string) => {
  if (url.endsWith('/agents')) return { ok: true, json: async () => ({ agents: [{ tmux_session: 'p1', ...(noId ? {} : { id: 'p1' }), state, confidence: 1 }] }) };
  return { ok: true, json: async () => ({ ok: true, pending_menu: null }) };
};

const held = new Map<string, { text: string; at: string | null; from: 'agent' | 'you' } | null>();
const refreshed: string[][] = [];
stream.setPreviewSource({ get: (id) => held.get(id) ?? null, refresh: (ids) => { refreshed.push([...ids]); } });

const client = () => {
  const frames: string[] = [];
  const res = { write: (s: string) => { frames.push(s); return true; }, on: () => res } as unknown as Response;
  return { frames, res };
};
const framesOf = (frames: string[], kind: 'status' | 'snapshot') => frames.filter((f) => f.startsWith(`event: ${kind}\n`))
  .map((f) => JSON.parse(/^data: (.*)$/m.exec(f)![1]));
const { frames, res } = client();           // may see p1
const other = client();                     // scoped to other seats only
const bare = client();                      // connected with no scope
const statusFrames = () => framesOf(frames, 'status') as { seat: string; status: string; last_preview?: unknown }[];
const until = async (ok: () => boolean, ms: number) => {
  const end = Date.now() + ms;
  while (!ok() && Date.now() < end) await new Promise((r) => setTimeout(r, 5));
  return ok();
};
const tick = () => status.noteMenuAnswered('zz');   // kicks one poll (status-stream kickGatewayPoll)

after(() => { stream.setPreviewSource(null); stream.stopStatusStream(); });

test('a seat row carries last_preview; a new line goes out on the next tick; the stream asks for refreshes', async () => {
  held.set('p1', { text: 'Checking the build.', at: '2026-12-13T20:00:00.000Z', from: 'agent' });
  stream.initStatusStream();
  stream.addStatusSSEClient(res, (id) => id === 'p1');
  stream.addStatusSSEClient(other.res, (id) => id === 'someone-else');
  stream.addStatusSSEClient(bare.res);
  assert.ok(await until(() => statusFrames().some((e) => e.seat === 'p1'), 2000), 'first tick lists the seat');
  assert.deepEqual(statusFrames().at(-1)!.last_preview, { text: 'Checking the build.', at: '2026-12-13T20:00:00.000Z', from: 'agent' });
  assert.ok(refreshed.some((ids) => ids.includes('p1')), 'a seat first seen is handed to the refresh');

  // Same preview, same status: nothing new is sent.
  await new Promise((r) => setTimeout(r, 50));
  const before = statusFrames().length;
  tick();
  await new Promise((r) => setTimeout(r, 100));
  assert.equal(statusFrames().length, before, 'an unchanged row is not sent again');

  // The reply lands: the seat goes idle (refresh asked), and the source now holds the new line.
  state = 'idle';
  const asked = refreshed.length;
  tick();
  assert.ok(await until(() => refreshed.length > asked, 1000), 'a status change asks for a refresh');
  held.set('p1', { text: 'All 20 checks pass.', at: '2026-12-13T20:01:00.000Z', from: 'agent' });
  await new Promise((r) => setTimeout(r, 50));
  tick();
  assert.ok(await until(() => statusFrames().some((e) => (e.last_preview as any)?.text === 'All 20 checks pass.'), 1000),
    'the new preview went out');

  // grok-gm r1 BLOCK: the stream is one broadcast. A client outside the seat's scope, or with no scope, gets the status
  // but never the line, on the live events and on a snapshot taken after the fact.
  for (const c of [other, bare]) {
    const seen = framesOf(c.frames, 'status').filter((e: any) => e.seat === 'p1');
    assert.ok(seen.length >= 2, 'it still gets the seat status');
    assert.ok(seen.every((e: any) => !('last_preview' in e)), 'never the preview');
  }
  const late = client(), lateOut = client();
  stream.addStatusSSEClient(late.res, (id) => id === 'p1');
  stream.addStatusSSEClient(lateOut.res, () => false);
  const snap = (c: { frames: string[] }) => framesOf(c.frames, 'snapshot').flatMap((f: any) => f.seats).find((e: any) => e.seat === 'p1');
  assert.equal(snap(late).last_preview.text, 'All 20 checks pass.', 'a snapshot carries it in scope');
  assert.equal('last_preview' in snap(lateOut), false, 'and not out of scope');
  assert.ok(JSON.stringify([other.frames, bare.frames, lateOut.frames]).indexOf('checks pass') === -1, 'the text never reaches them');
});

test('a client connecting after the last poll gets the CURRENT preview in its snapshot, not the poll-time one', async () => {
  held.set('p1', { text: 'newer than the last poll', at: '2026-12-13T20:05:00.000Z', from: 'agent' });
  const late = client();
  stream.addStatusSSEClient(late.res, () => true);
  const seat = framesOf(late.frames, 'snapshot').flatMap((f: any) => f.seats).find((e: any) => e.seat === 'p1');
  assert.equal(seat.last_preview.text, 'newer than the last poll');
});

test('a gateway row with no agent id carries no preview (the list keys by agent id; no competing null)', async () => {
  noId = true;
  held.set('p1', { text: 'x', at: null, from: 'agent' });
  const before = statusFrames().length;
  state = state === 'idle' ? 'working' : 'idle';
  tick();
  assert.ok(await until(() => statusFrames().length > before, 1000));
  assert.equal('last_preview' in statusFrames().at(-1)!, false);
  noId = false;
});

test('with no preview source the field is absent (a client keeps what it had)', async () => {
  stream.setPreviewSource(null);
  state = state === 'idle' ? 'working' : 'idle';
  const before = statusFrames().length;
  tick();
  assert.ok(await until(() => statusFrames().length > before, 1000));
  assert.equal('last_preview' in statusFrames().at(-1)!, false);
});
