// Card attach (card guard v2): the card an operator-facing reply is ABOUT rides on its `cards`, decided once per reply.
// A FIXTURE model only: the real hedged call (react-decider-model hedgedJson + parseAttach) runs against a fake fetch
// with fixture keys, so no test ever reaches the network. Run: npx tsx --test src/services/card-attach.test.ts
import { testTmpDir } from '../lib/testTmp.js';
import { test, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync, readFileSync, existsSync, rmSync } from 'node:fs';
import { join } from 'node:path';

const dir = testTmpDir('card-attach-');
mkdirSync(join(dir, 'state'), { recursive: true });
process.env.ORCHESTRA_DIR = dir;
process.env.HOME = join(dir, 'home');
process.env.MSG_DB_PATH = join(dir, 'no-tasks.db');
process.env.APPROVAL_DB_PATH = join(dir, 'state', 'tasks.db');
if (!process.env.ORCHESTRA_CONFIG) {
  process.env.ORCHESTRA_CONFIG = join(new URL('../../..', import.meta.url).pathname, 'orchestra.example.toml');
}
// Fixture key names only (the fake fetch below answers; nothing leaves the process).
writeFileSync(join(dir, '.env.secrets'), 'OPENAI_API_KEY=fixture\nGEMINI_API_KEY=fixture\n');

const { startCardAttach, modelAttach, lastTurn, tailItems } = await import('./card-attach.js');
const { getDecision, closeAttachStores, defaultAttachedFor } = await import('../lib/cardAttachStore.js');
const { stampCards } = await import('../lib/turnCards.js');
const { candidatesFor, parseAttach, judge } = await import('../lib/cardAttach.js');

const CODEX = 'apr_23d5fcc0_199724';
const PENDING = [
  { id: 'apr_11110000_1', from_agent: 'dashboard-dev', title: 'Ship the new card tray layout (one row per person)?', created_at: '2027-01-01T10:05:00Z' },
  { id: 'apr_11110000_2', from_agent: 'dashboard-dev', title: 'Tray: collapse waiting cards by seat?', created_at: '2027-01-01T10:04:00Z' },
  { id: CODEX, from_agent: 'billing-pm', title: 'Top up Codex credits by $50?', summary: 'The Codex balance is under $5; a top-up keeps the reviewers running.', created_at: '2027-01-01T10:03:00Z' },
  { id: 'apr_22220000_3', from_agent: 'gm', title: 'Merge #1040 (postcall overdue)?', created_at: '2027-01-01T10:02:00Z' },
  { id: 'apr_33330000_4', from_agent: 'gm', title: 'Rotate the staging key?', created_at: '2027-01-01T10:01:00Z' },
];

const NOW = Date.parse('2027-01-01T12:00:00Z');
let n = 0;
const turn = (operator: string, reply: string, extra: any = {}) => ({
  agent: 'gm', session: 'sess-1',
  opener: { kind: 'text', role: 'user', text: operator, ts: '2027-01-01T11:59:00Z', ...extra },
  reply: { kind: 'text', role: 'assistant', text: reply, ts: '2027-01-01T11:59:30Z', uuid: `reply-${++n}` },
});

/** A fake OpenAI/Gemini endpoint: `answer(userText)` gives the model's raw JSON text, or 'hang' (never answers until
 *  aborted), or 'http500'. Every call is recorded. */
function fakeFetch(answer: (user: string, system: string) => string) {
  const calls: { url: string; user: string; system: string }[] = [];
  const f = (async (url: any, init: any) => {
    const body = JSON.parse(String(init?.body ?? '{}'));
    const openai = String(url).includes('openai');
    const system = openai ? body.messages[0].content : body.systemInstruction.parts[0].text;
    const user = openai ? body.messages[1].content : body.contents[0].parts[0].text;
    calls.push({ url: String(url), user, system });
    const raw = answer(user, system);
    if (raw === 'hang') {
      return new Promise((_res, rej) => init?.signal?.addEventListener('abort', () => rej(new Error('aborted'))));
    }
    if (raw === 'http500') return { ok: false, status: 500, json: async () => ({}) };
    return {
      ok: true, status: 200,
      json: async () => (openai
        ? { choices: [{ message: { content: raw } }], usage: { prompt_tokens: 512, completion_tokens: 21 } }
        : { candidates: [{ content: { parts: [{ text: raw }] } }], usageMetadata: { promptTokenCount: 480, candidatesTokenCount: 19 } }),
    };
  }) as unknown as typeof fetch;
  return { f, calls };
}

function attach(answer: (user: string, system: string) => string, opts: { pending?: any[]; env?: NodeJS.ProcessEnv } = {}) {
  const ff = fakeFetch(answer);
  const a = startCardAttach({
    orch: dir, noWatch: true, settleMs: 0, now: () => NOW, env: opts.env ?? {},
    model: modelAttach(dir, ff.f, 50, 300),
    pending: () => opts.pending ?? PENDING,
    resolveShort: (s) => PENDING.filter((p) => p.id.startsWith(`${s}_`)).map((p) => p.id),
    ownerOf: (sid) => (sid === 'sess-1' ? 'gm' : null),
  });
  return { ...a, calls: ff.calls };
}

const logRows = () => {
  const p = join(dir, 'logs', 'card-attach.jsonl');
  return existsSync(p) ? readFileSync(p, 'utf-8').trim().split('\n').map((l) => JSON.parse(l)) : [];
};
/** The reply as a chat window renders it: stampCards with the store as its second source (no created cards). */
const rendered = (t: ReturnType<typeof turn>) =>
  stampCards([{ ...t.opener }, { ...t.reply }], 'gm', () => [], defaultAttachedFor(dir))[1];

beforeEach(() => { rmSync(join(dir, 'state', 'card-attach.off'), { force: true }); });

test("today's false triggers attach nothing (the model says null; a tempted weak pick is refused too)", async () => {
  const a = attach((user) => (user.includes('tray now shows') || user.includes('Cards waiting 120')
    ? '{"id": null, "confidence": 0.9, "why": "talks about the tray, no card"}' : '{"id": null, "confidence": 0.5}'));
  for (const [op, reply] of [['how does the tray look now?', 'The card tray now shows one row per person.'],
                             ['where are we on the backlog?', 'Cards waiting 120 now, down from 138.']]) {
    const t = turn(op, reply);
    await a.decideTurn(t);
    const d = getDecision(dir, t.reply.uuid);
    assert.equal(d?.card_id, null, reply);
    assert.equal(d?.reason, 'model-null');
    assert.equal(rendered(t).cards, undefined, 'no chip');
  }
  // the tray-ish cards were candidates (the model saw the temptation and said no)
  assert.ok(a.calls[0].user.includes('apr_11110000_1') && a.calls[0].user.includes('apr_11110000_2'));
  const weak = attach(() => '{"id": "apr_11110000_1", "confidence": 0.79, "why": "tray"}');
  const t = turn('how does the tray look now?', 'The card tray now shows one row per person.');
  await weak.decideTurn(t);
  assert.equal(getDecision(dir, t.reply.uuid)?.reason, 'weak');
  assert.equal(rendered(t).cards, undefined);
});

test('the Codex top-up: exactly that card rides on the reply, with its tokens logged', async () => {
  const a = attach((user) => (user.includes('Codex top-up')
    ? `{"id": "${CODEX}", "confidence": 0.93, "why": "reply discusses the Codex top-up card"}` : '{"id": null, "confidence": 0.9}'));
  const t = turn('what about the Codex top-up', 'The Codex balance is under $5, so the reviewers stop soon. Approving the $50 top-up keeps them running; I would do it today.');
  const row = await a.decideTurn(t);
  assert.equal(row?.card_id, CODEX);
  assert.equal(a.calls.length, 1);
  assert.deepEqual(rendered(t).cards, [CODEX]);
  const log = logRows().find((r) => r.reply_uuid === t.reply.uuid);
  assert.equal(log.outcome, 'attach');
  assert.equal(log.card_id, CODEX);
  assert.equal(log.model, 'gpt-4.1-mini');
  assert.equal(log.tokens_in, 512);
  assert.equal(log.tokens_out, 21);
  assert.ok(log.candidates.includes(CODEX) && log.candidates.length <= 8);
  assert.equal(typeof log.latency_ms, 'number');
  assert.equal(log.text, undefined, 'no message text in the log');
  // decided once: a second Stop for the same reply neither calls the model nor changes it
  await a.decideTurn(t);
  assert.equal(a.calls.length, 1);
});

test('a short id resolves to its full id with no model call, and never a double chip', async () => {
  const a = attach(() => { throw new Error('the model must not be called'); });
  const t = turn('what about the Codex top-up', 'It is card apr_23d5fcc0, the Codex top-up.');
  const row = await a.decideTurn(t);
  assert.equal(row?.card_id, CODEX);
  assert.equal(row?.reason, 'short-id');
  assert.equal(a.calls.length, 0);
  assert.equal(rendered(t).cards, undefined, 'the text\'s short id is the chip; no second one under the reply');
  assert.equal(logRows().find((r) => r.reply_uuid === t.reply.uuid).outcome, 'resolved');
});

test('two plausible, confidence 0.7, malformed JSON, a timeout, a failed call: nothing', async () => {
  const cases: [string, string][] = [
    [`{"id": ["${CODEX}", "apr_22220000_3"], "confidence": 0.9, "why": "both"}`, 'two-ids'],
    [`{"id": "${CODEX} or apr_22220000_3", "confidence": 0.9, "why": "either"}`, 'two-ids'],
    [`{"id": "${CODEX}", "confidence": 0.7, "why": "maybe"}`, 'weak'],
    ['{"id": "apr_99999999_9", "confidence": 0.95}', 'not-a-candidate'],
    ['{"id": "apr_23d5fcc0_199724", "confidence": ', 'no-answer'],
    ['not json at all', 'no-answer'],
    ['hang', 'no-answer'],
    ['http500', 'no-answer'],
  ];
  for (const [raw, reason] of cases) {
    const a = attach(() => raw);
    const t = turn('what about the Codex top-up', 'The Codex top-up is still waiting on you.');
    await a.decideTurn(t);
    const d = getDecision(dir, t.reply.uuid);
    assert.equal(d?.card_id, null, raw);
    assert.equal(d?.reason, reason, raw);
    assert.equal(rendered(t).cards, undefined, raw);
  }
});

test('a reply that already names the full id, a quiet reply, a secret: decided nothing, no model call', async () => {
  const a = attach(() => { throw new Error('the model must not be called'); });
  for (const [reply, reason] of [[`Your card ${CODEX} is waiting.`, 'full-id'],
                                 ['Your card is still waiting.\n\n⤷ quiet', 'quiet'],
                                 ['Your card is still waiting.\n\n⤷ continuing', 'quiet']]) {
    const t = turn('what about the Codex top-up', reply);
    await a.decideTurn(t);
    assert.equal(getDecision(dir, t.reply.uuid)?.reason, reason);
  }
  const t = turn('top up Codex, the verification code is 482913', 'Done, the Codex top-up card is waiting.');
  await a.decideTurn(t);
  assert.equal(getDecision(dir, t.reply.uuid)?.reason, 'sensitive');
  assert.equal(a.calls.length, 0);
});

test('the kill switch file (and CARD_ATTACH=0): nothing attached, no model call, nothing stored', async () => {
  const a = attach(() => `{"id": "${CODEX}", "confidence": 0.95}`);
  writeFileSync(join(dir, 'state', 'card-attach.off'), '');
  const t = turn('what about the Codex top-up', 'The Codex top-up is waiting on you.');
  assert.equal(await a.decideTurn(t), null);
  assert.equal(a.calls.length, 0);
  assert.equal(getDecision(dir, t.reply.uuid), null);
  assert.equal(logRows().find((r) => r.reply_uuid === t.reply.uuid).reason, 'off');
  rmSync(join(dir, 'state', 'card-attach.off'));
  const envOff = attach(() => `{"id": "${CODEX}", "confidence": 0.95}`, { env: { CARD_ATTACH: '0' } });
  const t2 = turn('what about the Codex top-up', 'The Codex top-up is waiting on you.');
  assert.equal(await envOff.decideTurn(t2), null);
  assert.equal(envOff.calls.length, 0);
  // switched back on, the same reply is decided (the switch never stored a decision)
  const on = attach(() => `{"id": "${CODEX}", "confidence": 0.95}`);
  assert.equal((await on.decideTurn(t2))?.card_id, CODEX);
});

test('a turn opened by mail, a task notice, hook feedback or "continue": no decision at all', async () => {
  const a = attach(() => `{"id": "${CODEX}", "confidence": 0.95}`);
  for (const op of ['[MSG from gm | high] (sent 0m ago) top up Codex?', '<task-notification>\n<task-id>x</task-id>',
                    'Stop hook feedback:\n[QUEUE-DIGEST] 3 new', 'continue']) {
    const t = turn(op, 'The Codex top-up is waiting on you.');
    assert.equal(await a.decideTurn(t), null, op);
    assert.equal(getDecision(dir, t.reply.uuid), null, op);
  }
  assert.equal(a.calls.length, 0);
});

test('no candidate card: nothing, no model call; a stale reply is never decided', async () => {
  const a = attach(() => `{"id": "${CODEX}", "confidence": 0.95}`, { pending: [] });
  const t = turn('what about the Codex top-up', 'The Codex top-up is waiting on you.');
  await a.decideTurn(t);
  assert.equal(getDecision(dir, t.reply.uuid)?.reason, 'no-candidates');
  assert.equal(a.calls.length, 0);
  const b = attach(() => `{"id": "${CODEX}", "confidence": 0.95}`);
  const old = turn('what about the Codex top-up', 'The Codex top-up is waiting on you.');
  old.reply.ts = '2027-01-01T11:00:00Z';
  assert.equal(await b.decideTurn(old), null);
  assert.equal(b.calls.length, 0);
});

test('candidates: the words ranking top 5 then the seat\'s own cards, at most 8, no id twice', () => {
  const many = Array.from({ length: 12 }, (_, i) => ({ id: `apr_4444000${i.toString(16)}_${i}`, from_agent: 'gm', title: `Own card ${i}` }));
  const c = candidatesFor([...PENDING, ...many], 'gm-g12', 'what about the Codex top-up', 'the top-up');
  assert.equal(c[0].id, CODEX);                                           // ranked first: title words
  assert.equal(c.length, 8);
  assert.equal(new Set(c.map((x) => x.id)).size, 8);
  assert.ok(c.some((x) => x.id === 'apr_22220000_3'));                    // the seat's own (gm-g12 is gm)
  assert.deepEqual(candidatesFor(PENDING, 'nobody', 'xyzzy', 'plugh'), []);
  // status words at the front of card titles ("Done:", "still open:") do not outrank the card the reply is about
  const noisy = [
    ...Array.from({ length: 6 }, (_, i) => ({ id: `apr_5555000${i}_${i}`, from_agent: 'intake-dev', title: `${i % 2 ? 'still open' : 'Done'}: email the notes now` })),
    { id: 'apr_66660000_1', from_agent: 'intake-dev', title: 'Connect your work email (step 1 of 2): paste the Google code' },
  ];
  const got = candidatesFor(noisy, 'gm', 'pull all my email', 'Once it is done, the sign-in on the card is still the only way to connect the work email, open it now.');
  assert.equal(got[0].id, 'apr_66660000_1');
});

test('the answer is read strictly', () => {
  assert.equal(parseAttach('{"confidence": 0.9}'), null);                  // no id field
  assert.equal(parseAttach('{"id": null}'), null);                         // no confidence
  assert.deepEqual(judge(parseAttach(`{"id": "${CODEX}", "confidence": 0.8}`)!, new Set([CODEX])), { card: CODEX, reason: 'attach' });
  assert.equal(judge(parseAttach(`{"id": "${CODEX}", "confidence": 0.8}`)!, new Set()).reason, 'not-a-candidate');
  assert.equal(judge(parseAttach('{"id": "none", "confidence": 1}')!, new Set([CODEX])).reason, 'model-null');
});

test('the trigger: a Stop in the pane file decides the transcript\'s last turn', async () => {
  const T = (s: number) => new Date(NOW - 60_000 + s * 1000).toISOString();
  const f = join(dir, 'sess-1.jsonl');
  const line = (o: any) => JSON.stringify(o) + '\n';
  writeFileSync(f,
    line({ type: 'user', uuid: 'u1', timestamp: T(0), message: { role: 'user', content: 'what about the Codex top-up' } })
    + line({ type: 'assistant', uuid: 'a1', timestamp: T(2), message: { id: 'm1', role: 'assistant', content: [{ type: 'text', text: 'Checking the balance.' }] } })
    + line({ type: 'assistant', uuid: 'a2', timestamp: T(5), message: { id: 'm2', role: 'assistant', content: [{ type: 'text', text: 'The Codex balance is under $5; the top-up card keeps the reviewers running.' }] } }));
  const turnRead = lastTurn(tailItems(f));
  assert.equal(turnRead?.reply.uuid, 'a2');
  const panes = join(dir, 'state', 'agent-events', 'panes');
  mkdirSync(panes, { recursive: true });
  const a = attach(() => `{"id": "${CODEX}", "confidence": 0.9}`);
  writeFileSync(join(panes, '7.json'), JSON.stringify({ pane: '%7', session_id: 'sess-1', transcript_path: f, event: 'PostToolUse' }));
  await a.onPaneEvent(join(panes, '7.json'));
  assert.equal(a.calls.length, 0, 'only a Stop decides');
  writeFileSync(join(panes, '7.json'), JSON.stringify({ pane: '%7', session_id: 'sess-1', transcript_path: f, event: 'Stop' }));
  await a.onPaneEvent(join(panes, '7.json'));
  assert.equal(getDecision(dir, 'a2')?.card_id, CODEX);
  writeFileSync(join(panes, '8.json'), JSON.stringify({ pane: '%8', session_id: 'someone-else', transcript_path: f, event: 'Stop' }));
  await a.onPaneEvent(join(panes, '8.json'));
  assert.equal(a.calls.length, 1, 'a session no seat owns is not decided');
  closeAttachStores();
});
