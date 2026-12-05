import { test } from 'node:test';
import assert from 'node:assert/strict';
import { dismissMenuCard } from './api';
import { shownQuestion } from './decisionCard';

// A card the server filled from the agent's log: menu.question is the whole question, question_visible the slice the
// pane shows. Dismissing it must find the live menu (Escape on the pane), not fall back to a server-only close.
const FULL = 'Move the nightly backup window to 02:00 so it stops colliding with the report build? Approve = one '
  + 'scheduler entry moves the job, survives a reboot; the report build keeps its slot inside the window.';
const SLICE = 'survives a reboot; the report build keeps its slot inside the window.';

function stubFetch(pendingQuestion: string) {
  const calls: { url: string; body?: unknown }[] = [];
  const real = globalThis.fetch;
  globalThis.fetch = (async (url: string, init?: { body?: string }) => {
    calls.push({ url: String(url), body: init?.body ? JSON.parse(init.body) : undefined });
    if (String(url).endsWith('/agents')) {
      return new Response(JSON.stringify([{ id: 'dev-demo', pending_menu: { question: pendingQuestion, context: '' } }]));
    }
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  }) as typeof fetch;
  return { calls, restore: () => { globalThis.fetch = real; } };
}

test('a filled card is dismissed on the pane, matched on what the pane showed', async () => {
  const f = stubFetch(SLICE);
  try {
    const card = { id: 'apr_f', agent_id: 'dev-demo', title: FULL, menu: { question: FULL, question_visible: SLICE } };
    assert.equal(await dismissMenuCard(card.id, card.agent_id, shownQuestion(card.menu, card.title)), null);
    const esc = f.calls.find((c) => c.url.endsWith('/agent-key'));
    assert.ok(esc, `expected an Escape on the pane, got ${f.calls.map((c) => c.url).join(', ')}`);
    assert.deepEqual((esc.body as { expect: unknown }).expect, { question: SLICE, context: '' });
  } finally { f.restore(); }
});

test('another question on screen is not dismissed: the card closes on the server', async () => {
  const f = stubFetch('Move the nightly backup window to 02:00');
  try {
    const card = { id: 'apr_f', agent_id: 'dev-demo', title: FULL, menu: { question: FULL, question_visible: SLICE } };
    assert.equal(await dismissMenuCard(card.id, card.agent_id, shownQuestion(card.menu, card.title)), null);
    assert.deepEqual(f.calls.map((c) => c.url), ['/api/agents', '/api/approvals/unified/apr_f/dismiss']);
  } finally { f.restore(); }
});
