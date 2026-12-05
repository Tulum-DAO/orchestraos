/**
 * GET /api/status/stream sends its headers at once, unbuffered, and a NAMED heartbeat (`event: ping`) that a
 * browser EventSource can see. A comment line (`: ping`) never reaches EventSource listeners.
 * Run: npx tsx --test src/services/status-stream.heartbeat.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { join } from 'node:path';
import type { Response } from 'express';

const dir = testTmpDir('status-heartbeat-');
process.env.REALTIME_STATUS_FILE = join(dir, 'status.json');
const { openStatusStream, getStatusSSEClientCount, STATUS_HEARTBEAT_MS } = await import('./status-stream.js');

function fakeRes() {
  const frames: string[] = [];
  const on: Record<string, Array<() => void>> = {};
  const handlers = { close: () => { for (const fn of on.close ?? []) fn(); } };
  const seen = { status: 0, headers: {} as Record<string, string>, flushed: false, noDelay: false };
  const res = {
    writeHead: (status: number, headers: Record<string, string>) => { seen.status = status; seen.headers = headers; return res; },
    flushHeaders: () => { seen.flushed = true; },
    socket: { setNoDelay: (flag: boolean) => { seen.noDelay = flag; } },
    write: (s: string) => { frames.push(s); return true; },
    on: (ev: string, fn: () => void) => { (on[ev] ??= []).push(fn); return res; },
  } as unknown as Response;
  return { res, frames, handlers, seen };
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

test('the default heartbeat is 15 s', () => {
  assert.equal(STATUS_HEARTBEAT_MS, 15_000);
});

test('headers go out at once with no proxy buffering; the stream opens with a retry hint', () => {
  const { res, frames, handlers, seen } = fakeRes();
  openStatusStream(res, 60_000);
  assert.equal(seen.status, 200);
  assert.equal(seen.headers['Content-Type'], 'text/event-stream');
  assert.equal(seen.headers['X-Accel-Buffering'], 'no');
  assert.match(seen.headers['Cache-Control'], /no-store/);
  assert.equal(seen.flushed, true);
  assert.equal(seen.noDelay, true);
  assert.equal(frames[0], 'retry: 3000\n\n');
  handlers.close();
});

test('the heartbeat is a named `event: ping` frame, never a comment line, and it stops on close', async () => {
  const before = getStatusSSEClientCount();
  const { res, frames, handlers } = fakeRes();
  openStatusStream(res, 20);
  assert.equal(getStatusSSEClientCount(), before + 1);
  await sleep(90);
  const pings = frames.filter((f) => f === 'event: ping\ndata: {}\n\n');
  assert.ok(pings.length >= 2, `expected at least 2 pings, got ${pings.length}`);
  assert.deepEqual(frames.filter((f) => f.startsWith(':')), [], 'no comment-only heartbeat');
  handlers.close();
  assert.equal(getStatusSSEClientCount(), before);
  const after = frames.length;
  await sleep(60);
  assert.equal(frames.length, after, 'no frame after close');
});

test('a socket without setNoDelay does not stop the stream', () => {
  const { res, frames, handlers } = fakeRes();
  (res as any).socket = undefined;
  (res as any).flushHeaders = undefined;
  openStatusStream(res, 60_000);
  assert.equal(frames[0], 'retry: 3000\n\n');
  handlers.close();
});
