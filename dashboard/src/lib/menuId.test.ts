// The shared menu id (#836, orchestraos-builder): a bridged menu's card row and the live menu (pending_menu) carry the
// same op_key `menu:<session>:<16-hex>`. Words repeat across menus (one question's pane slice can equal another's whole
// text, and the bridge re-shows a menu on its old row), so when both carry the id the card and the menu are paired by
// it alone; the words are the fallback only where the id is absent (a permission prompt, a codex or answer-in-terminal
// menu, part 2+ of a multi-part question, a gateway before #836).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dismissMenuCard } from './api';
import { cardIsLiveMenu, keptMenuCard, linkedMenuCard, menuIdOf } from './decisionCard';

const A = 'menu:sess-1:0123456789abcdef';
const B = 'menu:sess-1:fedcba9876543210';
const Q = 'Approve the scheduler change?';

const cards = [
  { id: 'apr_a', kind: 'menu', agent_id: 'dev-demo', title: Q, op_key: A, menu: { question: Q } },
  { id: 'apr_b', kind: 'menu', agent_id: 'dev-demo', title: Q, op_key: B, menu: { question: Q } },
];

test('the live menu with an id finds its own card, not an older one with the same words', () => {
  assert.equal(linkedMenuCard(cards, 'dev-demo', Q, B)?.id, 'apr_b');
  assert.equal(linkedMenuCard(cards, 'dev-demo-gen3', Q, A)?.id, 'apr_a');
});

test('the id wins over the words: a card with other words but the id is the card', () => {
  const filled = [{ ...cards[1], title: 'Long context... ' + Q, menu: { question: 'Long context... ' + Q, question_visible: 'context... ' + Q } }];
  assert.equal(linkedMenuCard(filled, 'dev-demo', Q, B)?.id, 'apr_b');
});

test('an id with no card yet finds none (the card appears seconds later), never a same-words card', () => {
  assert.equal(linkedMenuCard([cards[0]], 'dev-demo', Q, B), undefined);
});

test('the id card must still be this agent\'s open menu card', () => {
  assert.equal(linkedMenuCard([{ ...cards[1], agent_id: 'pm-demo' }], 'dev-demo', Q, B), undefined);
  assert.equal(linkedMenuCard([{ ...cards[1], menu: { question: Q, read_only: true } }], 'dev-demo', Q, B), undefined);
  assert.equal(linkedMenuCard([{ ...cards[1], kind: 'approval' }], 'dev-demo', Q, B), undefined);
});

test('no id (permission, codex, part 2+, older gateway): the words, as before', () => {
  assert.equal(linkedMenuCard(cards, 'dev-demo', Q)?.id, 'apr_a');
  assert.equal(linkedMenuCard(cards, 'dev-demo', Q, null)?.id, 'apr_a');
  assert.equal(linkedMenuCard(cards, 'dev-demo', Q, '')?.id, 'apr_a');
  // An op_key that is not a bridged menu's names no live menu.
  assert.equal(linkedMenuCard(cards, 'dev-demo', Q, 'red-alert:r1')?.id, 'apr_a');
});

test('menuIdOf: only menu: keys are menu ids', () => {
  assert.equal(menuIdOf({ op_key: A }), A);
  assert.equal(menuIdOf({ op_key: 'red-alert:r1' }), null);
  assert.equal(menuIdOf({ op_key: null }), null);
  assert.equal(menuIdOf(null), null);
});

test('cardIsLiveMenu: by id when both carry one, else by the words', () => {
  assert.equal(cardIsLiveMenu(A, Q, { question: Q, op_key: A }), true);
  assert.equal(cardIsLiveMenu(A, Q, { question: Q, op_key: B }), false);
  assert.equal(cardIsLiveMenu(A, 'other words', { question: Q, op_key: A }), true);
  assert.equal(cardIsLiveMenu(A, Q, { question: Q }), true);
  assert.equal(cardIsLiveMenu(A, 'other words', { question: Q }), false);
  assert.equal(cardIsLiveMenu(null, Q, { question: Q, op_key: A }), true);
  assert.equal(cardIsLiveMenu(null, '', { question: '' }), false);
});

function stubFetch(pending: { question: string; op_key?: string }) {
  const calls: { url: string; body?: unknown }[] = [];
  const real = globalThis.fetch;
  globalThis.fetch = (async (url: string, init?: { body?: string }) => {
    calls.push({ url: String(url), body: init?.body ? JSON.parse(init.body) : undefined });
    if (String(url).endsWith('/agents')) {
      return new Response(JSON.stringify([{ id: 'dev-demo', pending_menu: { ...pending, context: '' } }]));
    }
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  }) as typeof fetch;
  return { calls, restore: () => { globalThis.fetch = real; } };
}

test('dismissing card A while menu B (same words) is up closes A on the server, never Escapes B', async () => {
  const f = stubFetch({ question: Q, op_key: B });
  try {
    assert.equal(await dismissMenuCard('apr_a', 'dev-demo', Q, A), null);
    assert.deepEqual(f.calls.map((c) => c.url), ['/api/agents', '/api/approvals/unified/apr_a/dismiss']);
  } finally { f.restore(); }
});

test('dismissing a card whose menu is up (same id) Escapes it, checked against the live words', async () => {
  const f = stubFetch({ question: 'context... ' + Q, op_key: A });
  try {
    assert.equal(await dismissMenuCard('apr_a', 'dev-demo', 'Long context... ' + Q, A), null);
    const esc = f.calls.find((c) => c.url.endsWith('/agent-key'));
    assert.ok(esc, `expected an Escape on the pane, got ${f.calls.map((c) => c.url).join(', ')}`);
    assert.deepEqual((esc.body as { expect: unknown }).expect, { question: 'context... ' + Q, context: '' });
  } finally { f.restore(); }
});

test('no id on the live menu (permission, part 2+, older gateway): the words decide, as before', async () => {
  const f = stubFetch({ question: Q });
  try {
    assert.equal(await dismissMenuCard('apr_a', 'dev-demo', Q, A), null);
    assert.ok(f.calls.some((c) => c.url.endsWith('/agent-key')));
  } finally { f.restore(); }
});

test('no id on the card (an agent\'s own decision): the words decide, as before', async () => {
  const f = stubFetch({ question: Q, op_key: B });
  try {
    assert.equal(await dismissMenuCard('apr_x', 'dev-demo', Q), null);
    assert.ok(f.calls.some((c) => c.url.endsWith('/agent-key')));
  } finally { f.restore(); }
});

const src = (p: string) => readFileSync(new URL(p, import.meta.url), 'utf8');

test('the menu dismiss sites that list bridged cards pass the card\'s op_key; the live menu card passes its own', () => {
  assert.match(src('../components/chat/PendingApprovalCard.tsx'),
    /dismissMenuCard\(item\.id, item\.agent_id, shownQuestion\(item\.menu, item\.title\), item\.op_key\)/);
  assert.match(src('../pages/Inbox.tsx'), /dismissMenuCard\(a\.id, a\.agent_id, shownQuestion\(a\.menu, a\.title\), a\.op_key\)/);
  assert.match(src('../components/chat/OptionsMenuCard.tsx'),
    /linkedMenuCard\(cardsQ\.data\?\.items \?\? \[\], agentId, menu\.question, menu\.op_key\)/);
});

test('a kept card is reused only for its own menu: a same-words menu with another id gets none until its card appears', () => {
  const seen = { key: 'k', card: cards[0] };
  assert.equal(keptMenuCard(seen, 'k', A)?.id, 'apr_a');
  assert.equal(keptMenuCard(seen, 'k', B), undefined);
  assert.equal(keptMenuCard(seen, 'k')?.id, 'apr_a');
  assert.equal(keptMenuCard(seen, 'k', 'red-alert:r1')?.id, 'apr_a');
  assert.equal(keptMenuCard(seen, 'other', A), undefined);
  assert.equal(keptMenuCard(null, 'k', A), undefined);
});

test('the live menu card reuses its kept card through keptMenuCard (with the live id)', () => {
  assert.match(src('../components/chat/OptionsMenuCard.tsx'), /const card = found \?\? keptMenuCard\(seen, menuKey, menu\.op_key,\s/);
});

test('only a PENDING card is linked: an answered row reusing the id (or the words) is never the live menu\'s card', () => {
  const answered = { ...cards[1], status: 'approved' };
  assert.equal(linkedMenuCard([answered], 'dev-demo', Q, B), undefined);
  assert.equal(linkedMenuCard([answered, { ...cards[1], id: 'apr_b2', status: 'pending' }], 'dev-demo', Q, B)?.id, 'apr_b2');
  assert.equal(linkedMenuCard([{ ...cards[0], status: 'rejected' }, cards[1]], 'dev-demo', Q)?.id, 'apr_b');
  assert.equal(linkedMenuCard([{ ...cards[1], status: 'pending' }], 'dev-demo', Q, B)?.id, 'apr_b');
});

test('a kept card answered elsewhere is dropped; one this card is sending to is kept', () => {
  const seen = { key: 'k', card: cards[0] };
  assert.equal(keptMenuCard(seen, 'k', A, true), undefined);
  assert.equal(keptMenuCard(seen, 'k', undefined, true), undefined);
  assert.equal(keptMenuCard(seen, 'k', A, false)?.id, 'apr_a');
});

test('the live menu card counts a resolved kept card as answered elsewhere only when it sent nothing itself', () => {
  const s = src('../components/chat/OptionsMenuCard.tsx');
  // Answered elsewhere = listed non-pending OR missing from a read (an answered bridged card drops out of the list).
  assert.match(s, /keptMenuCard\(seen, menuKey, menu\.op_key,\s*!sent && !!cardsQ\.data && \(!keptNow \|\| \(keptNow\.status \?\? 'pending'\) !== 'pending'\)\)/);
  assert.match(s, /const beginAnswer = \(\) => \{ setSent\(true\);/);
  assert.match(s, /const submitCard = async \(answers: PartAnswer\[\]\): Promise<string \| null> => \{\n\s+setSent\(true\);\n\s+const problem = await submit\(answers\);\n\s+if \(problem !== null\) setSent\(false\);/);
  assert.match(s, /parts=\{parts\} onSubmit=\{submitCard\}/);
  assert.match(s, /return \(ok = true\) => \{ if \(ok\) answered\(at\); else setSent\(false\); \};/);
  assert.match(s, /setSeen\(\{ key: menuKey, card: found \}\); setSent\(false\);/);
});

test('the multi-part and tick-box cards report each send\'s outcome to the live card (finish(ok)), success or not', () => {
  const mp = src('../components/chat/MultiPartCard.tsx');
  assert.match(mp, /const problem = submitOutcome\(status, body\);\n\s+finish\?\.\(!problem\);\n\s+if \(!problem\) onAnswered\?\.\(\);/);
  assert.match(mp, /const problem = await answerCheckboxMenu\(agentId, cardId, answers\);\n\s+finish\?\.\(!problem\);\n\s+if \(!problem\) onAnswered\?\.\(\);/);
});
