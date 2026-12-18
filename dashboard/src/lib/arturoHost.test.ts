import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  pickHostPage, setArturoHost, getArturoHost, subscribeArturoHost, withHost, hostCallFields, hostCardLabel,
  HOST_SUMMARY_MAX, HOST_TITLE_MAX,
} from './arturoHost.ts';
import { contextFrame } from './nativeVoice.ts';

// Arturo used from inside another app (the finance tracker's widget): the host page rides on every context the pane
// sends. In the dashboard nothing is published, so every helper is a no-op there.

const PAGE = { app: 'spending-tracker', route: '/spending-tracker/activity', title: 'Spending · Transactions',
  summary: 'November 2026: 3 transactions shown.\nVisible rows:\n- Blue Bottle -$5.40' };

test('a host page is validated and bounded', () => {
  assert.deepEqual(pickHostPage(PAGE), PAGE);
  const big = pickHostPage({ ...PAGE, title: 't'.repeat(500), summary: 'line\n'.repeat(10) + 'x'.repeat(5000) })!;
  assert.ok(big.title!.length <= HOST_TITLE_MAX && big.summary!.length <= HOST_SUMMARY_MAX);
  assert.ok(big.summary!.startsWith('line\nline'));                  // one fact per line survives
  assert.equal(pickHostPage({ ...PAGE, app: 'Spending Tracker' }), null);
  assert.equal(pickHostPage({ ...PAGE, route: 'activity' }), null);
  assert.equal(pickHostPage('nope'), null);
});

test('the dashboard (no host) is unchanged: turn context, call fields, card label', () => {
  setArturoHost(null);
  const ctx = { route: '/approvals', entityKind: 'approvals' };
  assert.equal(withHost(ctx), ctx);
  assert.deepEqual(hostCallFields(null), {});
  assert.equal(hostCardLabel(null), null);
  assert.equal(withHost(null, pickHostPage(PAGE)), null);            // the page-context card deleted: nothing at all
});

test('a turn from the tracker carries the app, the tracker route, the widget route and the page', () => {
  const host = pickHostPage(PAGE)!;
  assert.deepEqual(withHost({ route: '/spending-tracker', entityKind: 'spending-tracker' }, host), {
    route: '/spending-tracker/activity', widgetRoute: '/spending-tracker', entityKind: 'spending-tracker',
    app: 'spending-tracker', page: { title: PAGE.title, summary: PAGE.summary },
  });
  assert.deepEqual(hostCallFields(host), { app: 'spending-tracker', page: { title: PAGE.title, summary: PAGE.summary } });
  assert.equal(hostCardLabel(host), 'Spending · Transactions');
});

test('the published page notifies once per change and refuses garbage', () => {
  let n = 0;
  const off = subscribeArturoHost(() => { n++; });
  assert.equal(setArturoHost(PAGE), true);
  assert.equal(setArturoHost({ ...PAGE }), true);                   // same page: no notification
  assert.equal(setArturoHost({ app: 'BAD' }), false);               // refused: the last good page stays
  assert.equal(getArturoHost()!.route, PAGE.route);
  setArturoHost({ ...PAGE, summary: 'changed' });
  setArturoHost(null);
  off();
  assert.equal(n, 3);
  assert.equal(getArturoHost(), null);
});

test('a native context frame inside the tracker carries the host page; dashboard frames are unchanged', () => {
  assert.deepEqual(JSON.parse(contextFrame('/spending-tracker', pickHostPage(PAGE))!), {
    type: 'context', app: 'spending-tracker', host: { route: PAGE.route, title: PAGE.title, summary: PAGE.summary },
  });
  assert.deepEqual(JSON.parse(contextFrame('/approvals')!), { type: 'context', page: 'Approvals' });
  assert.equal(contextFrame('/spending-tracker'), null);              // the widget route alone is no tab
});
