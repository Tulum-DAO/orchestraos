/**
 * The dashboard's multi-part answer waits for the gateway (gm msg_933f3226): /menu-submit replays every part key by key
 * with a read-back per tick (PR #794), which can pass 25 s on a 4-part menu with own words; a proxy that gives up
 * first shows the person an error for an answer that is still landing.
 *
 * Run: npx tsx --test src/routes/agents.menu-submit-timeout.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { MENU_SUBMIT_PROXY_TIMEOUT_MS } from './agents.js';

test('the menu-submit proxy waits 60 s, and only that route does', () => {
  assert.equal(MENU_SUBMIT_PROXY_TIMEOUT_MS, 60000);
  const src = readFileSync(new URL('./agents.ts', import.meta.url), 'utf8');
  assert.match(src, /gatewayPost\('\/menu-submit', [^;]*MENU_SUBMIT_PROXY_TIMEOUT_MS\)/);
  assert.match(src, /gatewayPost\('\/agent-menu-capture', \{ session \}, 25000\)/);
});
