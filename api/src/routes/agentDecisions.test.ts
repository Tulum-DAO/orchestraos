import { test } from 'node:test';
import assert from 'node:assert/strict';
import { decisionStatus, menuAnswerDecisions, decisionDelivery, menuBatchRecords } from './agents.js';

test('a card reads as pending, answered, expired, withdrawn, dismissed or replaced', () => {
  const now = Date.parse('2026-10-26T12:00:00Z');
  assert.equal(decisionStatus({ status: 'pending', expires_at: '2026-10-27T00:00:00Z' }, now), 'pending');
  // nothing expires on its own: past expires_at it is still waiting; only a swept card reads as expired
  assert.equal(decisionStatus({ status: 'pending', expires_at: '2026-10-25T00:00:00Z' }, now), 'pending');
  assert.equal(decisionStatus({ status: 'expired', expires_at: '2026-10-25T00:00:00Z' }, now), 'expired');
  assert.equal(decisionStatus({ status: 'resumed' }, now), 'answered');
  assert.equal(decisionStatus({ status: 'answered' }, now), 'answered');
  assert.equal(decisionStatus({ status: 'pending', retired_at: '2026-10-25T00:00:00Z' }, now), 'withdrawn');
  assert.equal(decisionStatus({ status: 'retired' }, now), 'withdrawn');
  assert.equal(decisionStatus({ status: 'discarded' }, now), 'dismissed');
  assert.equal(decisionStatus({ status: 'pending', superseded_by: 'req-2' }, now), 'superseded');
});

test('menu answers: this session only, newest window, as one-line answered entries', () => {
  const since = Date.parse('2026-10-20T00:00:00Z');
  const lines = [
    JSON.stringify({ session: 'pm-demo', at: '2026-10-26T12:00:00Z', question: 'Proceed?', dismissed: true, option_n: null }),
    JSON.stringify({ session: 'pm-demo', at: '2026-10-26T12:05:00Z', question: 'Which one?', option_n: '2', label: 'The second', dismissed: false }),
    JSON.stringify({ session: 'other', at: '2026-10-26T12:06:00Z', question: 'Not ours', option_n: '1' }),
    JSON.stringify({ session: 'pm-demo', at: '2026-10-01T00:00:00Z', question: 'Too old', option_n: '1' }),
    'not json',
  ];
  const out = menuAnswerDecisions(lines, 'pm-demo', 'pm-demo', since);
  assert.equal(out.length, 2);
  assert.equal(out[0].kind, 'menu_answer');
  assert.equal(out[0].answer, 'dismiss');
  assert.equal(out[0].state, 'answered');
  assert.equal(out[1].option_n, '2');
  assert.deepEqual(out[1].menu, { options: [{ n: '2', label: 'The second' }] });
  assert.notEqual(out[0].id, out[1].id);
});

test('a web answer is the person at the dashboard; an agent that answered stays named', () => {
  const since = Date.parse('2026-12-02T00:00:00Z');
  const lines = [
    JSON.stringify({ session: 's', at: '2026-12-02T10:00:00Z', question: 'Q', option_n: '1', label: 'Yes', by: 'shaw', surface: 'web' }),
    JSON.stringify({ session: 's', at: '2026-12-02T10:01:00Z', question: 'Q', option_n: '1', label: 'Yes', by: 'gm' }),
  ];
  const [web, agent] = menuAnswerDecisions(lines, 's', 's', since);
  // the dashboard line names `answered_by` as a third party ("shaw · Chose: 1"); the person who tapped is "you"
  assert.equal(web.answered_by, null);
  assert.equal(web.answer_surface, 'web');
  assert.equal(agent.answered_by, 'gm');
  assert.equal(agent.answer_surface, null);
});

test('delivery: held while an answer waits for its agent, delivered once it is in the pane', () => {
  assert.equal(decisionDelivery({ status: 'answered', resumed_at: null }), 'held');
  assert.equal(decisionDelivery({ status: 'resumed', resumed_at: '2026-10-27T04:00:02Z' }), 'delivered');
  assert.equal(decisionDelivery({ status: 'answered', resumed_at: '2026-10-27T04:00:02Z' }), 'delivered');
  assert.equal(decisionDelivery({ status: 'pending' }), null);
  assert.equal(decisionDelivery({ status: 'expired' }), null);
});

test('a multi-part answer record carries its parts and the batch as sent, skips included; unreadable rows are left out', () => {
  const parts = [{ index: 0, question: 'Which colour?', options: [{ n: '1', label: 'Blue' }] }, { index: 1, question: 'Which size?', options: [] }];
  const out = menuBatchRecords([
    { id: 'apr_a', answered_at: '2026-10-29T10:00:00Z', menu: JSON.stringify({ parts }),
      answer_text: JSON.stringify([{ part: 0, ns: ['1'] }, { part: 1, skipped: true }]) },
    { id: 'apr_b', menu: '{not json', answer_text: '[]' },
    { id: 'apr_c', menu: JSON.stringify({ question: 'single' }), answer_text: '[]' },
  ]);
  assert.deepEqual(out, [{ id: 'apr_a', answered_at: '2026-10-29T10:00:00Z', parts,
    answers: [{ part: 0, ns: ['1'] }, { part: 1, skipped: true }] }]);
});

test('a card looked up by its id, in any state: the feed shape with its op_key, whether it mirrors a terminal menu, and its multi-part record', async () => {
  const { cardLookup } = await import('./agents.js');
  const parts = [{ index: 0, question: 'Which colour?', options: [{ n: '1', label: 'Blue' }] }];
  const answered = cardLookup({ id: 'apr_x', status: 'resumed', answer: 'batch', op_key: 'menu:dev-demo:abc', origin: 'menu_bridge',
    options: '[]', menu: JSON.stringify({ parts }), answer_text: JSON.stringify([{ part: 0, ns: ['1'] }]), answered_at: '2026-10-29T10:00:00Z',
    resumed_at: '2026-10-29T10:00:01Z' });
  assert.equal(answered.state, 'answered');
  assert.equal(answered.delivery, 'delivered');
  assert.equal(answered.terminal, true);
  // the same op_key the feed and the live pending_menu carry, so a chip's card pairs with the live menu by id (gm msg_5beba5cf)
  assert.equal(answered.op_key, 'menu:dev-demo:abc');
  assert.deepEqual(answered.batch, { id: 'apr_x', answered_at: '2026-10-29T10:00:00Z', parts, answers: [{ part: 0, ns: ['1'] }] });
  const waiting = cardLookup({ id: 'apr_y', status: 'pending', kind: 'menu', options: '["Yes","No"]', menu: 'not json' });
  assert.equal(waiting.state, 'pending');
  assert.deepEqual(waiting.options, ['Yes', 'No']);
  assert.equal(waiting.menu, null);
  assert.equal(waiting.terminal, false);
  assert.equal(waiting.batch, null);
  assert.equal(waiting.op_key, null);
});
