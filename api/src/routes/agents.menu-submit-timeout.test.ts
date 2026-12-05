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

test('the dashboard proxy in front waits longer than the API, for this route only (r1 BLOCKER: it cut at 30 s)', () => {
  const proxy = readFileSync(new URL('../../../dashboard-proxy.js', import.meta.url), 'utf8');
  const m = proxy.match(/MENU_SUBMIT_PROXY_TIMEOUT_MS=(\d+)/);
  assert.ok(m, 'dashboard-proxy.js has its own menu-submit timeout');
  assert.ok(Number(m![1]) > MENU_SUBMIT_PROXY_TIMEOUT_MS,
    `proxy ${m![1]} ms must outlast the API's ${MENU_SUBMIT_PROXY_TIMEOUT_MS} ms`);
  assert.match(proxy, /isMenuSubmit\(req\)\?MENU_SUBMIT_PROXY_TIMEOUT_MS:undefined\)/);
  // the route test: POST to an agent's menu-submit only (not menu-capture, not a GET)
  const fn = proxy.match(/function isMenuSubmit\(req\)\{return (.*?);\}/);
  assert.ok(fn);
  const isMenuSubmit = new Function('req', `return ${fn![1]};`) as (r: { method: string; url: string }) => boolean;
  assert.equal(isMenuSubmit({ method: 'POST', url: '/api/agents/gm/menu-submit' }), true);
  assert.equal(isMenuSubmit({ method: 'POST', url: '/api/agents/gm/menu-submit?x=1' }), true);
  assert.equal(isMenuSubmit({ method: 'GET', url: '/api/agents/gm/menu-submit' }), false);
  assert.equal(isMenuSubmit({ method: 'POST', url: '/api/agents/gm/menu-capture' }), false);
  assert.equal(isMenuSubmit({ method: 'POST', url: '/api/agents/gm/menu-submit-x' }), false);
});
