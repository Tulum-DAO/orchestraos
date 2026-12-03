/**
 * Recording 12-03 10:21 (gm msg_1c44be46): an answered menu stayed in the feed until the next screen scan finished
 * (3.8-8.4 s), so the client kept an answerable copy of the card; and a seat holding a question menu read as
 * "Waiting for your answer: permission" because 'waiting_permission' is the detector's state for ANY dialog.
 *
 * Pure functions only: nothing here runs the detector.
 * Run: npx tsx --test src/services/agent-status.menuAnswered.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { stripAnsweredMenus, waitingFor, type DetectorStatus } from './agent-status.js';

const menu = (kind: string) => ({ kind, question: 'Card apr_97fd0744: Status?', options: [{ n: '1', label: 'Done' }] });
const seat = (session: string, state: string, pending_menu?: unknown): DetectorStatus =>
  ({ session, state, activity: 'Waiting for confirmation', ...(pending_menu ? { pending_menu } : {}) });

test('a menu answered after the scan started leaves that snapshot; the seat reads working', () => {
  const data = new Map([['gm', seat('gm', 'waiting_permission', menu('options'))],
                        ['other', seat('other', 'waiting_permission', menu('permission'))]]);
  const changed = stripAnsweredMenus(data, new Map([['gm', 2_000]]), 1_000);
  assert.deepEqual(changed, ['gm']);
  assert.equal(data.get('gm')!.pending_menu, undefined);
  assert.equal(data.get('gm')!.state, 'working');
  // another seat's menu is untouched
  assert.equal((data.get('other')!.pending_menu as any).kind, 'permission');
  assert.equal(data.get('other')!.state, 'waiting_permission');
});

test('a scan that started after the answer read the new screen: a menu on it is a new menu and stays', () => {
  const data = new Map([['gm', seat('gm', 'waiting_permission', menu('options'))]]);
  assert.deepEqual(stripAnsweredMenus(data, new Map([['gm', 1_000]]), 2_000), []);
  assert.ok(data.get('gm')!.pending_menu);
  assert.equal(data.get('gm')!.state, 'waiting_permission');
});

test('a seat with no menu in the snapshot is left as it is', () => {
  const data = new Map([['gm', seat('gm', 'idle')]]);
  assert.deepEqual(stripAnsweredMenus(data, new Map([['gm', 2_000]]), 1_000), []);
  assert.equal(data.get('gm')!.state, 'idle');
});

test('waiting_for: a question menu is a question, never a permission', () => {
  assert.equal(waitingFor(seat('gm', 'waiting_permission', menu('options'))), 'question');
  assert.equal(waitingFor(seat('gm', 'waiting_permission', menu('yes_no'))), 'question');
  assert.equal(waitingFor(seat('gm', 'waiting_permission', menu('permission'))), 'permission');
  assert.equal(waitingFor(seat('gm', 'waiting_permission')), null, 'no menu read: unknown, not permission');
  assert.equal(waitingFor(seat('gm', 'working', menu('options'))), null, 'not waiting');
});
