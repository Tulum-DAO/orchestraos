// Answering a card frees the composer at once. A stale reading of that same menu never re-locks it.
// A different menu, or a different held status with no menu, locks again.
import { test, mock } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { ANSWER_HOLD_MS, answeredHolds, menuKey, menuReplyFrees } from './answeredMenu.ts';
import { composerGate } from './composerGate.ts';

const src = (p: string) => readFileSync(new URL(p, import.meta.url), 'utf8');
const MENU = { question: 'Which option?', context: '', options: [{ n: '1', label: 'First' }, { n: '2', label: 'Second' }] };
const OTHER = { question: 'Push the audience now?', context: '', options: [{ n: '1', label: 'Yes' }, { n: '2', label: 'No' }] };

test('the server still reports the answered menu (and waiting): the composer is free, a send waits', () => {
  const key = menuKey(MENU);
  assert.equal(composerGate({ state: 'waiting', pendingMenu: MENU }).send, 'blocked', 'before the answer: locked');
  const answered = answeredHolds({ key, seq: 1, status: 'waiting' }, key, 'waiting');
  assert.equal(answered, true);
  const g = composerGate({ state: 'waiting', pendingMenu: MENU, answered });
  assert.equal(g.send, 'enabled');
  assert.equal(g.send === 'enabled' && g.queued, true, 'the agent is taking the answer in: the send waits');
  assert.equal(composerGate({ state: 'waiting', pendingMenu: null, answered: answeredHolds({ key, seq: 1, status: 'waiting' }, null, 'waiting') }).send, 'enabled');
  assert.equal(composerGate({ state: 'waiting_permission', pendingMenu: null, answered: true }).send, 'enabled');
});

test('a different menu locks again at once; nothing answered is the old lock', () => {
  const answered = answeredHolds({ key: menuKey(MENU), seq: 1, status: 'waiting' }, menuKey(OTHER), 'waiting');
  assert.equal(answered, false, 'a new question is not the answered one');
  assert.equal(composerGate({ state: 'waiting', pendingMenu: OTHER, answered }).send, 'blocked');
  assert.equal(answeredHolds(null, menuKey(MENU)), false);
  assert.equal(answeredHolds(undefined, null), false);
  assert.equal(answeredHolds({ key: null, seq: 2, status: 'waiting' }, menuKey(MENU), 'waiting'), false);
  assert.equal(composerGate({ state: 'stopped', pendingMenu: null, answered: true }).send, 'blocked');
  assert.equal(composerGate({ state: 'retired', pendingMenu: null, answered: true }).send, 'blocked');
  assert.equal(composerGate({ state: 'stopped', pendingMenu: MENU, answered: true }).send, 'blocked');
  assert.equal(composerGate({ state: 'offline', pendingMenu: MENU, answered: true }).send, 'blocked');
});

test('no menu reported: only the status when the answer was sent is lag; a new prompt locks', async () => {
  const key = menuKey(MENU);
  assert.equal(answeredHolds({ key, seq: 1, status: 'waiting' }, null, 'waiting'), true);
  const fresh = answeredHolds({ key, seq: 1, status: 'waiting' }, null, 'waiting_permission');
  assert.equal(fresh, false);
  assert.equal(composerGate({ state: 'waiting_permission', pendingMenu: null, answered: fresh }).send, 'blocked');
  const { useAnsweredMenus } = await import('../stores/answeredMenus.ts');
  const st = () => useAnsweredMenus.getState();
  st().answered('seat-b', key, 'waiting');
  assert.equal(answeredHolds(st().byAgent['seat-b'], null, 'waiting_permission'), false, 'B locks');
  st().saw('seat-b', null, 'waiting_permission');
  assert.equal(st().byAgent['seat-b'], undefined, 'B ended the hold for good');
  st().answered('seat-c', key, 'waiting');
  st().saw('seat-c', key, 'waiting');
  assert.ok(st().byAgent['seat-c'], 'the answered menu itself keeps the hold');
  st().saw('seat-c', menuKey(OTHER), 'waiting');
  assert.equal(st().byAgent['seat-c'], undefined, 'another menu: the agent moved on');
  assert.equal(composerGate({ state: 'waiting', pendingMenu: null, answered: answeredHolds(st().byAgent['seat-c'], null, 'waiting') }).send,
    'blocked', "B with no captured menu and A's old status locks");
  st().answered('seat-x', key, 'waiting');
  st().saw('seat-x', null, 'waiting');
  assert.ok(st().byAgent['seat-x'], 'the lag itself keeps the hold');
  st().saw('seat-x', null, 'working');
  assert.equal(st().byAgent['seat-x'], undefined, 'the seat moved on: the hold is over');
});

test('the store frees the lock the moment the answer is recorded, and lets go after one list poll', async () => {
  mock.timers.enable({ apis: ['setTimeout'] });
  try {
    const { useAnsweredMenus } = await import('../stores/answeredMenus.ts');
    const key = menuKey(MENU);
    const gateNow = () => composerGate({ state: 'waiting', pendingMenu: MENU,
      answered: answeredHolds(useAnsweredMenus.getState().byAgent['draft-lock'], key) });
    assert.equal(gateNow().send, 'blocked');
    useAnsweredMenus.getState().answered('draft-lock', key, 'waiting');
    assert.equal(gateNow().send, 'enabled');
    mock.timers.tick(ANSWER_HOLD_MS - 1);
    assert.equal(gateNow().send, 'enabled', 'a stale reading inside the hold never re-locks');
    useAnsweredMenus.getState().answered('draft-lock', key, 'waiting');
    mock.timers.tick(1);
    assert.equal(gateNow().send, 'enabled', "the first answer's timer leaves the newer answer alone");
    mock.timers.tick(ANSWER_HOLD_MS);
    assert.equal(useAnsweredMenus.getState().byAgent['draft-lock'], undefined);
    assert.equal(gateNow().send, 'blocked', 'after the hold the server is the truth again');
  } finally {
    mock.timers.reset();
  }
});

test('wiring: every answer path on the chat card frees the lock; the page passes it to the gate', () => {
  const card = src('../components/chat/OptionsMenuCard.tsx');
  assert.match(card, /const answered = \(statusAtPick: string \| undefined\) => \{ markAnswered\(agentId, thisMenu, statusAtPick \?\? ''\); refreshAgents\(\); \};/);
  assert.match(card, /const submit = async \(answers: PartAnswer\[\]\): Promise<string \| null> => \{\s*const statusAtPick = atPick\.current;/);
  assert.match(card, /const dismiss = async \(\): Promise<string \| null> => \{\s*const statusAtPick = atPick\.current;/);
  assert.match(card, /if \(r\.status === 200 && r\.ok\) \{ setDone\(true\); answered\(statusAtPick\); return null; \}/);
  assert.match(card, /\/answer`, withChatSeat\(body, seat\)\);[\s\S]{0,240}setDone\(true\);\s*answered\(statusAtPick\);\s*return null;/);
  // The finisher says whether the send went through; only one that did is recorded (a failed one frees `sent`).
  assert.match(card, /const beginAnswer = \(\) => \{ setSent\(true\); const at = atPick\.current; return \(ok = true\) => \{ if \(ok\) answered\(at\); else setSent\(false\); \}; \};/);
  assert.match(card, /<MultiPartAnswer [^>]*beginAnswer=\{beginAnswer\} \/>/);
  assert.match(card, /<CheckboxMenuAnswer [\s\S]*?beginAnswer=\{beginAnswer\} \/>/);
  assert.match(src('../components/chat/TranscriptChatView.tsx'), /<OptionsMenuCard [^>]*menu=\{pendingMenu\} status=\{state\} \/>/);
  const page = src('../pages/AgentPage.tsx');
  assert.match(page, /const justAnswered = answeredHolds\(answeredMenu, reportedKey, seatStatus\);/);
  assert.match(page, /useEffect\(\(\) => \{ if \(answeredMenu\) sawReading\(agentId, reportedKey, seatStatus\); \}/);
  assert.match(page, /pendingMenu: seatMenu,\s*subagents: [^\n]*\n\s*answered: justAnswered,/);
});

test('a held-prompt reading older than the list read does not lock the seat the list says is free', async () => {
  const { overlayLiveStatus, staleHold, LIST_CACHE_MS } = await import('./liveStatusOverlay.ts');
  const row = { id: 'pm-intentmagic', status: 'idle', has_pending_menu: false, pending_menu: null };
  const seat = { status: 'waiting_permission', at: 1000, has_pending_menu: false, pending_menu: null };
  const [after] = overlayLiveStatus([row], { 'pm-intentmagic': seat }, 5000);
  assert.equal(after.status, 'idle');
  assert.equal(composerGate({ state: after.status, pendingMenu: after.pending_menu }).send, 'enabled');
  const [during] = overlayLiveStatus([row], { 'pm-intentmagic': { ...seat, at: 2500 } }, 2000);
  assert.equal(overlayLiveStatus([row], { 'pm-intentmagic': seat }, 1000 + LIST_CACHE_MS)[0].status, 'waiting_permission');
  assert.equal(overlayLiveStatus([row], { 'pm-intentmagic': seat }, 1001 + LIST_CACHE_MS)[0].status, 'idle');
  assert.equal(during.status, 'waiting_permission');
  assert.equal(composerGate({ state: during.status, pendingMenu: during.pending_menu }).send, 'blocked');
  assert.equal(overlayLiveStatus([row], { 'pm-intentmagic': seat })[0].status, 'waiting_permission');
  const menuSeat = { status: 'waiting', at: 1000, has_pending_menu: true, pending_menu: MENU };
  assert.equal(staleHold(menuSeat, row, 5000), true);
  assert.equal(staleHold(menuSeat, { ...row, status: 'waiting', has_pending_menu: true, pending_menu: MENU }, 5000), false);
  assert.equal(staleHold({ status: 'working', at: 1000 }, row, 5000), false);
});

test('wiring: the list read records when it started; a confirmed dismiss frees the lock, a replaced menu does not', () => {
  const hook = src('../hooks/useAgents.ts');
  assert.match(hook, /const started = Date\.now\(\);\s*const data = await fetchAgents\(\);/);
  assert.match(hook, /queryFn: timedFetchAgents,/);
  assert.doesNotMatch(hook, /WeakMap/);
  assert.match(hook, /if \(!signal\?\.aborted\) polledAt = Math\.max\(polledAt \?\? 0, started\);/);
  assert.match(hook, /const overlaid = overlayAgentsPayload\(base, live, q\.data && q\.dataUpdatedAt \? polledAt : undefined\);/);
  assert.match(hook, /\}, \[q\.data, q\.dataUpdatedAt, live\]\);/);
  const card = src('../components/chat/OptionsMenuCard.tsx');
  assert.match(card, /if \(r\.status === 200 && r\.ok\) \{ setDismissed\(true\); answered\(statusAtPick\); return null; \}/);
  assert.match(card, /if \(r\.reason === 'answer_in_terminal'\) return r\.error \|\| TERMINAL_ONLY;/);
  assert.match(card, /if \(r\.reason === 'busy'\) return r\.activity \|\| BUSY_PANE;/);
  assert.match(card, /if \(menuReplyFrees\(r, 'pick'\)\) \{ answered\(statusAtPick\); return GONE; \}/);
  assert.match(card, /if \(menuReplyFrees\(r, 'dismiss'\)\) \{ answered\(statusAtPick\); return GONE; \}/);
});

test('a gone reply frees the composer; a menu that is still up does not', () => {
  assert.equal(menuReplyFrees({ status: 409 }, 'pick'), true);
  assert.equal(menuReplyFrees({ status: 409, reason: 'menu_gone' }, 'dismiss'), true);
  assert.equal(menuReplyFrees({ status: 404 }, 'dismiss'), true, 'a dismiss of a missing menu frees the lock');
  assert.equal(menuReplyFrees({ status: 404 }, 'pick'), false, 'a pick that misses does not free a menu that may still be up');
  assert.equal(menuReplyFrees({ status: 409, reason: 'instance_mismatch' }, 'pick'), false);
  assert.equal(menuReplyFrees({ status: 409, reason: 'answer_in_terminal' }, 'pick'), false);
  assert.equal(menuReplyFrees({ status: 409, reason: 'answer_in_terminal' }, 'dismiss'), false);
  assert.equal(menuReplyFrees({ status: 409, reason: 'busy' }, 'pick'), false);
  assert.equal(menuReplyFrees({ status: 409, reason: 'busy' }, 'dismiss'), false);
  assert.equal(menuReplyFrees({ status: 403 }, 'pick'), false);
  assert.equal(menuReplyFrees({ status: 428 }, 'dismiss'), false);
  assert.equal(menuReplyFrees({ status: 500 }, 'pick'), false);
  assert.equal(menuReplyFrees({ status: 200 }, 'dismiss'), false);
  assert.equal(menuReplyFrees(null, 'pick'), false);
});
