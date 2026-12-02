/**
 * Who answered a menu from the dashboard (gm 12-02, msg_d1009583): the API answers the gateway's /agent-key as the
 * fleet bearer, which names no person, so the request says who (X-Actor operator:web:<user>) and the gateway records
 * the answer as that person on the web.
 *
 * Run: npx tsx --test src/routes/agents.menu-actor.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { menuAnswerActor } from './agents.js';

test('the actor names the person on the web, bounded', () => {
  assert.equal(menuAnswerActor('shaw'), 'operator:web:shaw');
  assert.equal(menuAnswerActor(' shaw '), 'operator:web:shaw');
  assert.equal(menuAnswerActor('x'.repeat(60)), 'operator:web:' + 'x'.repeat(48));
});

test('a name fetch cannot send in a header is cut to what it can, never a failed answer', () => {
  assert.equal(menuAnswerActor('bob@example.com'), 'operator:web:bob@example.com');
  assert.equal(menuAnswerActor('Shaw Cole'), 'operator:web:Shaw Cole');
  assert.equal(menuAnswerActor('ショウ'), 'operator:web');
  assert.equal(menuAnswerActor('zoë\n'), 'operator:web:zo');
  for (const who of ['ショウ', 'zoë', '\u{1F600}x', 'a\r\nX-Evil: 1']) {
    assert.doesNotThrow(() => new Headers({ 'X-Actor': menuAnswerActor(who) }), who);
  }
});

test('no person is still the web', () => {
  assert.equal(menuAnswerActor(undefined), 'operator:web');
  assert.equal(menuAnswerActor(''), 'operator:web');
});

test('every /agent-key call carries the actor, from the principal', () => {
  const src = readFileSync(new URL('./agents.ts', import.meta.url), 'utf8');
  const fn = src.slice(src.indexOf('async function gatewayKey('), src.indexOf('async function gatewayModel('));
  assert.match(fn, /fetch\(`\$\{GATEWAY_URL\}\/agent-key`/);
  assert.match(fn, /'X-Actor': actor/);
  assert.match(src, /const actor = menuAnswerActor\(changedBy\(req\)\);/);
});
