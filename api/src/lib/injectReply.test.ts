import { test } from 'node:test';
import assert from 'node:assert/strict';
import { injectRefusalReply, wantsHeld } from './injectReply.js';

test('a held gateway answer is a 200 that says held, never a 502 the client would resend', () => {
  const r = injectRefusalReply({ delivered: false, held: true, message_id: 'msg_1', reason: 'busy', activity: 'x' });
  assert.equal(r.status, 200);
  assert.deepEqual(r.body, { injected: false, held: true, message_id: 'msg_1', state: 'held_for_boundary',
                             reason: 'busy', activity: 'x' });
});

test('without held the old contract stands: busy is 409, anything else 502', () => {
  assert.equal(injectRefusalReply({ delivered: false, busy: true, reason: 'busy' }).status, 409);
  assert.equal(injectRefusalReply({ delivered: false, reason: 'unverified_submit' }).status, 502);
  assert.equal(injectRefusalReply({ delivered: false, busy: true }).body.held, undefined);
});

test('a hold the gateway could not store is a 503 that says so, never held and never a busy 409', () => {
  const r = injectRefusalReply({ delivered: false, hold_failed: true, reason: 'busy', state: 'working' });
  assert.equal(r.status, 503);
  assert.equal(r.body.hold_failed, true);
  assert.equal(r.body.held, false);
});

test('only an accepts list naming held asks for held', () => {
  assert.equal(wantsHeld({ accepts: ['held'] }), true);
  assert.equal(wantsHeld({ accepts: ['send-states', 'held'] }), true);
  assert.equal(wantsHeld({ accepts: 'held' }), false);
  assert.equal(wantsHeld({}), false);
  assert.equal(wantsHeld(null), false);
});
