// A menu answer that did not reach the agent is not an answer: a 200 with delivered:false used to draw as done.
// Now the card says "Not confirmed" with the server's reason and step, and stays open.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { answerCheckboxMenu, submitOutcome, type GatewayReply } from './menuSubmit.ts';

const STOPPED: GatewayReply = { ok: true, delivered: false, delivery: 'toggle_not_landed',
  replay: { reason: 'toggle_not_landed', phase: 'ticks' } };

test('RED: a 200 with delivered:false is "Not confirmed" with the reason and the step, never answered', () => {
  const said = submitOutcome(200, STOPPED);
  assert.notEqual(said, null, 'a replay that stopped is not an answer');
  assert.match(said!, /^Not confirmed: a tick did not land \(at ticks\)\./);
  assert.match(submitOutcome(200, { ok: true, delivered: false, replay: { reason: 'review_mismatch', phase: 'review' } })!,
    /Not confirmed: the review screen did not match the answers \(at review\)/);
  assert.match(submitOutcome(200, { ok: true, delivered: false, delivery: 'pane_busy' })!, /Not confirmed: pane_busy\./);
  assert.match(submitOutcome(200, { ok: true, delivered: false })!, /Not confirmed: the agent’s screen did not show it answered/);
});

test('answered only when it reached the agent: delivered:true, or the closed menu\'s recorded answer (menu_gone)', () => {
  assert.equal(submitOutcome(200, { ok: true, delivered: true }), null);
  assert.equal(submitOutcome(200, { ok: true, delivered: false, delivery: 'menu_gone' }), null, 'the gateway hands the recorded answer on');
  assert.match(submitOutcome(200, { ok: true } as GatewayReply)!, /Not confirmed/);
  assert.match(submitOutcome(409, { ok: false, reason: 'card_mismatch' })!, /replaced by a newer one/);
  assert.match(submitOutcome(0, {})!, /Couldn’t reach OrchestraOS/);
  assert.match(submitOutcome(200, { ok: false, reason: 'no_durable_row' })!, /isn’t on the server yet/);
});

test('the tick-box card reads the same rule', async () => {
  const reply = (status: number, body: GatewayReply) => async () => ({ status, body });
  const ticks = [{ ns: ['1'] }] as never;
  assert.match((await answerCheckboxMenu('gm', 'apr_9', ticks, reply(200, STOPPED)))!, /a tick did not land \(at ticks\)/);
  assert.equal(await answerCheckboxMenu('gm', 'apr_9', ticks, reply(200, { ok: true, delivered: false, delivery: 'menu_gone' })), null);
});

test('wiring: the multi-part card answers through submitOutcome (it stays open on a problem)', () => {
  const src = readFileSync(new URL('../components/chat/MultiPartCard.tsx', import.meta.url), 'utf8');
  const at = src.indexOf('export function MultiPartAnswer');
  const fn = src.slice(at, src.indexOf('export function CheckboxMenuAnswer'));
  assert.match(fn, /const problem = submitOutcome\(status, body\);\n\s+finish\?\.\(!problem\);\n\s+if \(!problem\) onAnswered\?\.\(\);\n\s+return problem;/);
  assert.doesNotMatch(fn, /body\.ok !== false\) \{ finish/, 'never "not refused" = answered');
  assert.match(src, /if \(!err\) \{ setS\(\{ \.\.\.state, at: 0 \}\); setPhase\('done'\); return; \}\n\s+sent\.current = false;\n\s+setProblem\(err\); setPhase\('answer'\);/);
  const lib = readFileSync(new URL('./menuSubmit.ts', import.meta.url), 'utf8');
  assert.match(lib, /return submitOutcome\(status, reply\);/, 'the tick-box card too');
  const card = readFileSync(new URL('../components/chat/OptionsMenuCard.tsx', import.meta.url), 'utf8');
  assert.match(card, /parts=\{tickParts\}/, 'the tick-box card is the one that takes several ticks');
  assert.match(card, /key=\{menuKey\}/);
  assert.match(card, /title="The agent is asking"/);
  assert.match(card, /onAnswered=\{\(\) => setDone\(true\)\}/);
});
