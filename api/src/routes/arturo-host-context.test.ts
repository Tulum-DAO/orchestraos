import { test } from 'node:test';
import assert from 'node:assert/strict';
import { pickContext, pickPage, PAGE_SUMMARY_MAX, PAGE_TITLE_MAX } from './arturo.js';

// Arturo used from inside another app (the finance tracker's Arturo button): the context's `app`, `widgetRoute` and
// `page` reach the proxy, bounded. Before this they were dropped here as unknown fields.

const CTX = { route: '/spending-tracker/activity', entityKind: 'spending-tracker', app: 'spending-tracker',
  widgetRoute: '/spending-tracker', page: { title: 'Spending · Transactions', summary: 'November 2026: 3 shown.\n- Blue Bottle -$5.40' } };

test('the host app, the widget route and the page are forwarded', () => {
  const r = pickContext(CTX);
  assert.ok(r.ok);
  assert.deepEqual(r.ok && r.value, CTX);
});

test('the page is bounded, line breaks kept', () => {
  const r = pickContext({ ...CTX, page: { title: 't'.repeat(400), summary: 'a\n\n\tb  c\n' + 'x'.repeat(5000), extra: 1 } });
  assert.ok(r.ok);
  const page = (r.ok && r.value.page) as { title: string; summary: string };
  assert.ok(page.title.length <= PAGE_TITLE_MAX && page.summary.length <= PAGE_SUMMARY_MAX);
  assert.ok(page.summary.startsWith('a\nb c\nxxx'));
  assert.equal(Object.keys(page).sort().join(','), 'summary,title');
});

test('a bad app or page is a 400 naming the field; the dashboard context is unchanged', () => {
  assert.deepEqual(pickContext({ ...CTX, app: 'Spending Tracker' }), { ok: false, refusal: { error: 'bad_context', field: 'context.app' } });
  assert.deepEqual(pickContext({ ...CTX, page: 'text' }), { ok: false, refusal: { error: 'bad_context', field: 'context.page' } });
  assert.deepEqual(pickContext({ ...CTX, page: { summary: 5 } }), { ok: false, refusal: { error: 'bad_context', field: 'context.page' } });
  assert.deepEqual(pickContext({ route: '/approvals', entityKind: 'approvals' }), { ok: true, value: { route: '/approvals', entityKind: 'approvals' } });
  assert.deepEqual(pickPage({}), {});
});
