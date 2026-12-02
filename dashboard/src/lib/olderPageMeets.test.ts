/**
 * An older page joins only the list it was read for. Opening a seat soon after a swap, the poll's window (every
 * generation, stitched) answered first and scrolling back asked for the page above IT; then the stream's snapshot
 * (the new generation alone) replaced the window, and the page was glued on top of that: the page's last line, then
 * the new generation's first, and everything between them gone from the chat (gm, swap 645: a reply Shaw read as
 * ignored, gm msg_61b0fcce). A page that lands on a list it was not read for is dropped; the next read starts from
 * the list as it is.
 * Run: npx tsx --test src/lib/olderPageMeets.test.ts   (from dashboard/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { firstCursor, landOlderPage, transcriptKey } from './threadKit/paging';

const line = (uuid: string, ts: string, kind = 'text') => ({ uuid, kind, ts, role: 'assistant', text: uuid });
// Two generations of one seat: g149 (a1..a9), then g150 after the swap (b1..b4).
const g149 = ['a1', 'a2', 'a3', 'a4', 'a5', 'a6', 'a7', 'a8', 'a9'].map((u, i) => line(u, `2026-11-30T21:5${i}:00Z`));
const g150 = ['b1', 'b2', 'b3', 'b4'].map((u, i) => line(u, `2026-11-30T23:1${i}:00Z`));
const poll = [...g149.slice(4), ...g150];        // the poll's window: stitched, a5..b4
const stream = g150;                             // the stream's snapshot: the new generation alone
const pageAbove = (cursor: string, all = [...g149, ...g150]) => all.slice(0, all.findIndex((x) => x.uuid === cursor));

test('a page read above the poll window, landing after the stream replaced it, is dropped (no gap)', () => {
  const from = firstCursor(poll)!;               // a6: the page holds a1..a5
  const landed = landOlderPage({ from, cursor: null, list: stream, page: pageAbove(from), keyOf: transcriptKey, firstCursor });
  assert.equal(landed, null, 'a5 above b1 would hide a6..a9');
});

test('a page that lands on the list it was read for joins it whole', () => {
  const from = firstCursor(poll)!;
  const landed = landOlderPage({ from, cursor: null, list: poll, page: pageAbove(from), keyOf: transcriptKey, firstCursor });
  assert.ok(landed);
  assert.deepEqual(landed.head.map((x) => x.uuid), [...g149, ...g150].map((x) => x.uuid));
});

test('the next page reads from the stored cursor and still joins while the list keeps it', () => {
  const head = [...g149.slice(3), ...g150];      // a4.. already joined, cursor names the page above a4
  const landed = landOlderPage({ from: 'a4', cursor: 'a4', list: head, page: g149.slice(0, 3), keyOf: transcriptKey, firstCursor });
  assert.ok(landed);
  assert.deepEqual(landed.head.map((x) => x.uuid), [...g149, ...g150].map((x) => x.uuid));
});

test('a stored cursor from another list (the pages were reset meanwhile) drops the page', () => {
  const landed = landOlderPage({ from: 'a4', cursor: null, list: stream, page: g149.slice(0, 3), keyOf: transcriptKey, firstCursor });
  assert.equal(landed, null);
});
