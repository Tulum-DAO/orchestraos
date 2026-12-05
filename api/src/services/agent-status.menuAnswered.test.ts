/**
 * Recording 12-03 10:21 (gm msg_1c44be46): an answered menu stayed in the feed until the gateway's next sweep stopped
 * flagging it (a ~6 s sweep, served up to 15 s old), so the client kept an answerable copy of the card; and a seat
 * holding a question menu read as "Waiting for your answer: permission" because 'waiting_permission' is the
 * detector's state for ANY dialog.
 *
 * Pure functions, then the REAL module against a fake gateway (as agent-status.menus.test.ts does). Nothing here runs
 * the detector. AGENT_STATUS_GW_TTL_MS is read at import, so it is set before the import.
 * Run: npx tsx --test src/services/agent-status.menuAnswered.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { DetectorStatus } from './agent-status.js';

process.env.AGENT_STATUS_GW_TTL_MS = '1';
const m = await import(`./agent-status.js?t=${Date.now()}`);
const { menuWasAnswered } = await import('../routes/agents.js');

const menu = (kind: string) => ({ kind, question: 'Card apr_97fd0744: Status?', options: [{ n: '1', label: 'Done' }] });
const seat = (session: string, state: string, pending_menu?: unknown): DetectorStatus =>
  ({ session, state, activity: 'Waiting for confirmation', ...(pending_menu ? { pending_menu } : {}) });

test('a menu answered after the read started leaves that snapshot; the seat reads working', () => {
  const data = new Map([['gm', seat('gm', 'waiting_permission', menu('options'))],
                        ['other', seat('other', 'waiting_permission', menu('permission'))]]);
  const changed = m.stripAnsweredMenus(data, new Map([['gm', 2_000]]), 1_000);
  assert.deepEqual(changed, ['gm']);
  assert.equal(data.get('gm')!.pending_menu, undefined);
  assert.equal(data.get('gm')!.state, 'working');
  // another seat's menu is untouched
  assert.equal((data.get('other')!.pending_menu as any).kind, 'permission');
  assert.equal(data.get('other')!.state, 'waiting_permission');
});

test('the gateway\'s has_pending_menu flag alone (no menu read yet) goes too', () => {
  const data = new Map([['gm', { ...seat('gm', 'waiting_permission'), has_pending_menu: true } as DetectorStatus]]);
  assert.deepEqual(m.stripAnsweredMenus(data, new Map([['gm', 2_000]]), 1_000), ['gm']);
  assert.equal(data.get('gm')!.has_pending_menu, undefined);
});

test('a read that started after the answer saw the new screen: a menu on it is a new menu and stays', () => {
  const data = new Map([['gm', seat('gm', 'waiting_permission', menu('options'))]]);
  assert.deepEqual(m.stripAnsweredMenus(data, new Map([['gm', 1_000]]), 2_000), []);
  assert.ok(data.get('gm')!.pending_menu);
  assert.equal(data.get('gm')!.state, 'waiting_permission');
});

test('a seat with no menu in the snapshot is left as it is', () => {
  const data = new Map([['gm', seat('gm', 'idle')]]);
  assert.deepEqual(m.stripAnsweredMenus(data, new Map([['gm', 2_000]]), 1_000), []);
  assert.equal(data.get('gm')!.state, 'idle');
});

test('waiting_for: a question menu is a question, never a permission', () => {
  assert.equal(m.waitingFor(seat('gm', 'waiting_permission', menu('options'))), 'question');
  assert.equal(m.waitingFor(seat('gm', 'waiting_permission', menu('yes_no'))), 'question');
  assert.equal(m.waitingFor(seat('gm', 'waiting_permission', menu('permission'))), 'permission');
  assert.equal(m.waitingFor(seat('gm', 'waiting_permission')), null, 'no menu read: unknown, not permission');
  assert.equal(m.waitingFor(seat('gm', 'working', menu('options'))), null, 'not waiting');
});

test('only a real answer clears the menu: 200, not ok:false, not a dry run', () => {
  assert.equal(menuWasAnswered({ status: 200, body: { ok: true } }), true);
  assert.equal(menuWasAnswered({ status: 200, body: { ok: true, dismissed: true } }), true);
  assert.equal(menuWasAnswered({ status: 200, body: { ok: true, armed: true } }), true);
  assert.equal(menuWasAnswered({ status: 200, body: { ok: true, armed: false } }), false, 'dry run typed nothing');
  assert.equal(menuWasAnswered({ status: 409, body: { ok: false, reason: 'menu_gone' } }), false);
  assert.equal(menuWasAnswered({ status: 428, body: { ok: false, needs_confirm: true } }), false);
});

test('a 200 that says the answer did not land leaves the menu up', () => {
  // The armed multi-part replay stopped with the menu still on screen: the answer is only on record.
  assert.equal(menuWasAnswered({ status: 200, body: { ok: true, armed: true, durable: true, delivered: false,
    delivery: 'unverified_submit' } }), false);
  assert.equal(menuWasAnswered({ status: 200, body: { ok: true, armed: true, durable: true, delivered: false,
    delivery: 'send_failed' } }), false);
  // A retry of an answer already on record typed nothing now.
  assert.equal(menuWasAnswered({ status: 200, body: { ok: true, durable: true, already: true, delivered: false } }), false);
  // The menu had already left the screen: nothing is waiting there any more.
  assert.equal(menuWasAnswered({ status: 200, body: { ok: true, armed: true, durable: true, delivered: false,
    delivery: 'menu_gone' } }), true);
  assert.equal(menuWasAnswered({ status: 200, body: { ok: true, armed: true, durable: true, delivered: true } }), true);
});

// ---- the live module against a fake gateway ----
const MENU = menu('options');
let now = 5_000_000;
let asOf: number | undefined;          // the gateway's sweep stamp, in SECONDS like watch_gateway.py's as_of
let flagged = true;                    // the gateway's has_pending_menu for s1
let screenMenu: unknown = MENU;
let onScreenRead: (() => void) | null = null;
m.statusDeps.readToken = () => 'sample-bearer';
m.statusDeps.now = () => now;
m.statusDeps.fetch = async (url: string) => {
  if (url.endsWith('/agents')) {
    return { ok: true, json: async () => ({ ...(asOf !== undefined ? { as_of: asOf } : {}), agents: [
      { tmux_session: 's1', id: 's1', state: 'waiting', confidence: 1, ...(flagged ? { has_pending_menu: true } : {}) },
    ] }) };
  }
  if (onScreenRead) { const f = onScreenRead; onScreenRead = null; f(); }
  return { ok: true, json: async () => ({ ok: true, pending_menu: screenMenu }) };
};
const reset = () => { m._resetStatusCache(); now = 5_000_000; asOf = undefined; flagged = true; screenMenu = MENU; onScreenRead = null; };

test('answered: the list drops the menu at once, and a gateway sweep from before the answer cannot bring it back', async () => {
  reset();
  asOf = now / 1000;
  assert.deepEqual((await m.getDetectorStates(5000)).get('s1')?.pending_menu, MENU, 'before: the menu is listed');
  now += 500;
  m.noteMenuAnswered('s1');
  const cached = await m.getDetectorStates(0);
  assert.equal(cached.get('s1')?.pending_menu, undefined, 'the snapshot dropped it at once');
  assert.equal(cached.get('s1')?.state, 'working');
  // The gateway still serves its old sweep (finished before the answer), flag and all.
  now += 1_000;
  const map = await m.getDetectorStates(5000);
  assert.equal(map.get('s1')?.pending_menu, undefined, 'an old sweep never re-attaches the answered menu');
  assert.equal(map.get('s1')?.has_pending_menu, undefined);
  assert.equal(m.waitingFor(map.get('s1')!), null);
});

test('a sweep that finished just after the answer may still have read the old screen: still dropped', async () => {
  reset();
  m.noteMenuAnswered('s1');
  asOf = (now + 3_000) / 1000;          // finished 3 s after the answer: it started before it
  now += 4_000;
  const map = await m.fetchGatewayStates({ includeMenus: true });
  assert.equal(map!.get('s1')?.has_pending_menu, undefined);
  assert.equal(map!.get('s1')?.pending_menu, undefined);
});

test('a sweep with no as_of is never trusted over an answer', async () => {
  reset();
  m.noteMenuAnswered('s1');
  now += 20_000;
  const map = await m.fetchGatewayStates({ includeMenus: true });
  assert.equal(map!.get('s1')?.has_pending_menu, undefined);
});

test('a sweep that started after the answer is believed: a new menu shows', async () => {
  reset();
  m.noteMenuAnswered('s1');
  const next = { ...menu('permission'), question: 'Run tests?' };
  screenMenu = next;
  asOf = (now + 12_000) / 1000;
  now += 12_500;
  const map = await m.fetchGatewayStates({ includeMenus: true });
  assert.deepEqual(map!.get('s1')?.pending_menu, next);
  assert.equal(map!.get('s1')?.state, 'waiting_permission');
  assert.equal(m.waitingFor(map!.get('s1')!), 'permission');
});

test('a screen read that started before the answer is not handed on, nor shared with the list', async () => {
  reset();
  onScreenRead = () => { m.noteMenuAnswered('s1'); };   // the answer lands while the read is in flight
  const got = await m.fetchGatewayMenus(['s1']);
  assert.equal(got.get('s1'), null, 'computed as no menu');
  now += 1_000;
  asOf = (now + 11_000) / 1000;   // a later, trusted sweep still flagging: the list must read the screen again
  screenMenu = null;
  now += 12_000;
  const map = await m.getDetectorStates(5000);
  assert.equal(map.get('s1')?.pending_menu, undefined);
});

test('an answer is forgotten after a minute: an old answer never hides a menu', async () => {
  reset();
  m.noteMenuAnswered('s1');
  now += 61_000;
  assert.equal(m.menuAnsweredAt('s1'), undefined);
  const map = await m.fetchGatewayStates({ includeMenus: true });
  assert.equal(map!.get('s1')?.has_pending_menu, true);
});

test('the stream forgets a screen read taken before the answer, keeps one taken after, and sends waiting_for', async () => {
  const { readBeforeAnswer, menuRead, fingerprint } = await import('./status-stream.js');
  assert.equal(readBeforeAnswer(menuRead(1_000, MENU, true), 2_000), true, 'read before the answer');
  assert.equal(readBeforeAnswer(menuRead(2_000, MENU, true), 2_000), true, 'read on the same tick');
  assert.equal(readBeforeAnswer(menuRead(3_000, MENU, false), 2_000), false, 'read after: the new screen');
  assert.equal(readBeforeAnswer(menuRead(1_000, MENU, true), undefined), false, 'no answer: keep');
  assert.equal(readBeforeAnswer(undefined, 2_000), false);
  const ev = { seat: 's', status: 'waiting_permission', ts: 0, pending_menu: MENU };
  assert.notEqual(fingerprint({ ...ev, waiting_for: 'question' }), fingerprint({ ...ev, waiting_for: 'permission' }),
    'a changed waiting_for goes out');
});
