import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createSendDedupe, sendIdOf, sendHash } from './sendDedupe.js';

const OK = { status: 200, body: { state: 'delivered' } };

test('an answered key replays inside the TTL and is forgotten after it', async () => {
  let t = 1_000;
  const d = createSendDedupe({ ttlMs: 600_000, now: () => t });
  const a = await d.claim('p', 'gm', 'key-00000001', 'h');
  assert.equal(a.kind, 'first');
  if (a.kind === 'first') a.finish(OK);
  t += 599_000;
  const b = await d.claim('p', 'gm', 'key-00000001', 'h');
  assert.equal(b.kind, 'replay');
  t += 2_000;                                       // TTL runs from the answer: 601 s later it is gone
  const c = await d.claim('p', 'gm', 'key-00000001', 'h');
  assert.equal(c.kind, 'first');
});

test('the map is capped: the oldest entries go first', async () => {
  const d = createSendDedupe({ max: 3 });
  for (let i = 0; i < 5; i++) {
    const c = await d.claim('p', 'gm', `key-0000000${i}`, 'h');
    if (c.kind === 'first') c.finish(OK);
  }
  assert.equal(d.size(), 3);
  assert.equal((await d.claim('p', 'gm', 'key-00000000', 'h')).kind, 'first');
  assert.equal((await d.claim('p', 'gm', 'key-00000004', 'h')).kind, 'replay');
});

test('a running send is never swept, however old', async () => {
  let t = 0;
  const d = createSendDedupe({ ttlMs: 10, now: () => t });
  const a = await d.claim('p', 'gm', 'key-00000001', 'h');
  t = 1_000;
  await d.claim('p', 'gm', 'key-00000002', 'h');    // a sweep runs here
  const waiting = d.claim('p', 'gm', 'key-00000001', 'h');
  if (a.kind === 'first') a.finish(OK);
  assert.equal((await waiting).kind, 'replay');
});

test('ids: only 8-64 of [A-Za-z0-9_-]; the hash covers the words and the attachments', () => {
  assert.equal(sendIdOf('c0ffee00-1111-4222-8333-444455556666'), 'c0ffee00-1111-4222-8333-444455556666');
  for (const bad of ['short', 'x'.repeat(65), 'has space1', '../../etc', 12345678, null, undefined]) assert.equal(sendIdOf(bad), null);
  assert.notEqual(sendHash('hi', []), sendHash('hi', ['1_a.png']));
  assert.notEqual(sendHash('hi', []), sendHash('hi ', []));
});

test('the cap never drops a claim whose send is still running', async () => {
  const d = createSendDedupe({ max: 2 });
  const live = await d.claim('p', 'gm', 'key-live0001', 'same');           // running, never finished yet
  const a = await d.claim('p', 'gm', 'key-done0001', 'h');
  if (a.kind === 'first') a.finish(OK);
  const b = await d.claim('p', 'gm', 'key-done0002', 'h');                  // over the cap: an answered one goes
  if (b.kind === 'first') b.finish(OK);
  const again = d.claim('p', 'gm', 'key-live0001', 'same');                 // must wait for the live one, not run
  if (live.kind === 'first') live.finish(OK);
  const r = await again;
  assert.equal(r.kind, 'replay');
  assert.equal(r.kind === 'replay' && r.waited, true);
});
