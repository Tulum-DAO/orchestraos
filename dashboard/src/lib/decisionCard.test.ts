import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  approvalAction, canSendWords, withInputKinds, isBuiltInExtra, linkedMenuCard, riskText, shownQuestion, visibleOptions,
} from './decisionCard';

const OPTIONS = [
  { n: '1', label: 'Example option', input_kind: 'direct' },
  { n: '2', label: 'Sample option', input_kind: 'direct' },
  { n: '3', label: 'Type something.', input_kind: 'free_text' },
  { n: '4', label: 'Chat about this', input_kind: 'chat' },
];

test("Claude Code's built-in extra rows are not drawn; other write-ins are", () => {
  assert.deepEqual(visibleOptions(OPTIONS).map((o) => o.n), ['1', '2']);
  assert.equal(isBuiltInExtra({ label: 'Other / write in…' }), false);
  assert.deepEqual(visibleOptions([{ n: '1', label: 'Other / write in…', input_kind: 'free_text' }]).map((o) => o.n), ['1']);
});

test('words alone need a write-in option to ride, even a hidden one', () => {
  assert.equal(canSendWords(OPTIONS), true);
  assert.equal(canSendWords(OPTIONS.slice(0, 2)), false);
});

test('risk reads "· N risk" material; none when absent', () => {
  assert.equal(riskText('Medium'), 'medium risk');
  assert.equal(riskText(null), '');
});

test('approve goes at once; deny needs a reason from the field', () => {
  assert.deepEqual(approvalAction('approve', ''), { kind: 'approve' });
  assert.deepEqual(approvalAction('deny', '   '), { kind: 'need-reason' });
  assert.deepEqual(approvalAction('deny', ' Not now '), { kind: 'deny', reason: 'Not now' });
});

test("a live menu's card is found by agent (any generation) and question", () => {
  const items = [
    { id: 'a', kind: 'menu', agent_id: 'dev-demo-gen2', title: 'Pick one?', menu: { question: 'Pick  one?' } },
    { id: 'b', kind: 'menu', agent_id: 'pm-demo', title: 'Pick one?', menu: { question: 'Pick one?' } },
    { id: 'c', kind: null, agent_id: 'dev-demo', title: 'Pick one?' },
  ];
  assert.equal(linkedMenuCard(items, 'dev-demo', 'Pick one?')?.id, 'a');
  assert.equal(linkedMenuCard(items, 'dev-demo', 'Something else?'), undefined);
  assert.equal(linkedMenuCard([{ ...items[0], menu: { question: 'Pick one?', read_only: true } }], 'dev-demo', 'Pick one?'), undefined);
});

test("a live menu's options get the server's kinds from their labels", () => {
  const out = withInputKinds([{ n: '1', label: 'Example' }, { n: '2', label: 'Type something.' }, { n: '3', label: 'Chat about this' },
    { n: '4', label: 'Write-in...' }, { n: '5', label: 'Sample', input_kind: 'free_text' }]);
  assert.deepEqual(out.map((o) => o.input_kind), ['direct', 'free_text', 'chat', 'free_text', 'free_text']);
});

// A long question the pane showed only a slice of: the server fills the card's question from the agent's log and
// keeps the slice as question_visible. The live menu carries the slice, so that is what the card is matched on.
const FULL = 'Move the nightly backup window to 02:00 so it stops colliding with the report build? Approve = one '
  + 'scheduler entry moves the job, survives a reboot; the report build keeps its slot inside the window.';
const SLICE = 'survives a reboot; the report build keeps its slot inside the window.';
const FILLED = { id: 'f', kind: 'menu', agent_id: 'dev-demo', title: FULL, menu: { question: FULL, question_visible: SLICE } };

test("a filled card is the live menu's card: matched on what the pane showed", () => {
  assert.equal(linkedMenuCard([FILLED], 'dev-demo', SLICE)?.id, 'f');
  assert.equal(linkedMenuCard([FILLED], 'dev-demo', ` ${SLICE.replace(/ /g, '\n')} `)?.id, 'f');   // re-wrapped
  assert.equal(linkedMenuCard([FILLED], 'dev-demo', 'Move the nightly backup window to 02:00'), undefined);
});

// With no live menu the chat answers the transcript's own AskUserQuestion, whose question is the FULL text (codex r66 r1
// MAJOR): the same filled card must still be found, or the card-only answers go dead while the card exists.
test('a filled card is still the transcript question\'s card: matched on the full text too', () => {
  assert.equal(linkedMenuCard([FILLED], 'dev-demo', FULL)?.id, 'f');
  assert.equal(linkedMenuCard([FILLED], 'other-seat', FULL), undefined);
  assert.equal(linkedMenuCard([{ ...FILLED, menu: { ...FILLED.menu, read_only: true } }], 'dev-demo', FULL), undefined);
});

test('the question a card shows on the pane: question_visible, else question, else the title', () => {
  assert.equal(shownQuestion(FILLED.menu, FULL), SLICE);
  assert.equal(shownQuestion({ question: 'Pick one?' }, 'title'), 'Pick one?');
  assert.equal(shownQuestion(null, 'title'), 'title');
  assert.equal(shownQuestion(undefined, null), '');
});
