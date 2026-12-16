/**
 * The react decider (services/react-decider.ts): no reaction is the default (the operator 12-15); at most one reaction
 * per operator message at pickup, only when the guards let it through (palette, shape, confidence, never upset, never
 * the emoji he saw last), never on machine input, a turn-end swap of a working reaction only, a kill switch, and the
 * model call's hedge (services/react-decider-model.ts). A temp data dir, a real ReactionStore, a fake model; no timers but the
 * model's own.
 *
 * Run: ORCHESTRA_CONFIG=../orchestra.example.toml npx tsx --test src/services/react-decider.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync, appendFileSync, readFileSync, existsSync } from 'fs';
import { join } from 'path';
import { testTmpDir } from '../lib/testTmp.js';
import { ReactionStore, type ReactionChange } from '../lib/reactions-store.js';
import { startReactDecider, frustrated, guard, reactable, sensitive, bareOk, type Decide, type DecideInput, type Decision } from './react-decider.js';
import { modelDecider, parseDecision, systemPrompt } from './react-decider-model.js';

const SID = 'sess-1111';
const T0 = Date.parse('2026-12-09T02:00:00.000Z');

function env(answer: (i: DecideInput) => Partial<Decision> | null = () => ({ emoji: '🔥', intent: 'celebrate' }),
  owners: Record<string, string> = { [SID]: 'gm' }) {
  const orch = testTmpDir('react-decider-');
  const panes = join(orch, 'state', 'agent-events', 'panes');
  mkdirSync(panes, { recursive: true });
  const transcript = join(orch, 't.jsonl');
  writeFileSync(transcript, JSON.stringify({ type: 'user', message: { role: 'user', content: 'old message' },
    uuid: 'u-old', timestamp: new Date(T0 - 3_600_000).toISOString(), sessionId: SID }) + '\n');
  const store = new ReactionStore(join(orch, 'state', 'reactions.db'));
  const published: ReactionChange[] = [];
  const asked: DecideInput[] = [];
  let clock = T0;
  const decide: Decide = async (i) => {
    asked.push(i);
    const a = answer(i);
    return a ? { emoji: null, intent: 'none', confidence: 0.9, model: 'fake', ms: 5, ...a } as Decision : null;
  };
  const d = startReactDecider({
    orch, noWatch: true, now: () => clock, decide,
    ownerOf: (sid) => owners[sid] ?? null,
    reactions: { list: (s, c) => store.list(s, c), toggle: (k, e) => store.toggle(k, e) },
    publish: (c) => { published.push(c); },
  });
  const pane = join(panes, '7.json');
  const event = async (ev: string, sid = SID) => {
    writeFileSync(pane, JSON.stringify({ pane: '%7', session_id: sid, transcript_path: transcript, event: ev, ts: clock / 1000 }));
    await d.onPaneEvent(pane);
    await d.inflight();
  };
  const user = (uuid: string, content: string, at = clock) => appendFileSync(transcript, JSON.stringify(
    { type: 'user', message: { role: 'user', content }, uuid, timestamp: new Date(at).toISOString(), sessionId: SID }) + '\n');
  const queued = (uuid: string, prompt: string, at = clock) => appendFileSync(transcript, JSON.stringify(
    { type: 'attachment', attachment: { type: 'queued_command', prompt, origin: { kind: 'human' } }, uuid,
      timestamp: new Date(at).toISOString(), sessionId: SID }) + '\n');
  const reply = (uuid: string, text: string) => appendFileSync(transcript, JSON.stringify(
    { type: 'assistant', message: { id: 'm-' + uuid, role: 'assistant', content: [{ type: 'text', text }] }, uuid,
      timestamp: new Date(clock).toISOString(), sessionId: SID }) + '\n');
  const mine = (agent = 'gm') => Object.fromEntries(Object.entries(store.list('agent-chat', agent))
    .map(([ref, rs]) => [ref, rs.filter((r) => r.reactor.kind === 'agent' && r.reactor.id === agent).map((r) => r.emoji)]));
  /** A second seat's session: its own transcript and pane. */
  const seat = (sid: string) => {
    const path = join(orch, `${sid}.jsonl`);
    writeFileSync(path, '');
    const p2 = join(panes, '8.json');
    return {
      user: (uuid: string, content: string) => appendFileSync(path, JSON.stringify(
        { type: 'user', message: { role: 'user', content }, uuid, timestamp: new Date(clock).toISOString(), sessionId: sid }) + '\n'),
      event: async (ev: string) => {
        writeFileSync(p2, JSON.stringify({ pane: '%8', session_id: sid, transcript_path: path, event: ev, ts: clock / 1000 }));
        await d.onPaneEvent(p2);
        await d.inflight();
      },
    };
  };
  const log = () => existsSync(join(orch, 'logs', 'react-decider.jsonl'))
    ? readFileSync(join(orch, 'logs', 'react-decider.jsonl'), 'utf-8').trim().split('\n').map((l) => JSON.parse(l)) : [];
  return { orch, d, store, published, asked, event, user, queued, reply, mine, log, transcript, seat,
    tick: (ms: number) => { clock += ms; } };
}

test('one reaction per operator message, as the agent, on the message the chat draws (its ref)', async () => {
  const e = env();
  await e.event('SessionStart');                      // first sight: the old backlog is never reacted to
  e.user('u-1', 'deploy the new build to staging');
  await e.event('UserPromptSubmit');
  await e.event('PreToolUse');                        // more hook events, same message: still one decision
  e.d.beatOnce(); await e.d.inflight();
  assert.deepEqual(e.mine(), { [`${SID}~u-1#0`]: ['🔥'] });
  assert.equal(e.asked.length, 1);
  assert.equal(e.published.length, 1);
  assert.deepEqual(e.published[0].reactor, { kind: 'agent', id: 'gm' });
  assert.ok(!e.mine()[`${SID}~u-old#0`], 'backlog stays untouched');
});

test("a new session's first message (the spawn brief) is never reacted to", async () => {
  const e = env();
  writeFileSync(e.transcript, '');
  e.user('u-brief', 'You are dev-seat-g2. Read /tmp/agent-init-dev-seat-g2.md and follow all instructions in it.');
  await e.event('UserPromptSubmit');
  e.user('u-1', 'deploy it');
  await e.event('UserPromptSubmit');
  assert.deepEqual(Object.keys(e.mine()), [`${SID}~u-1#0`]);
});

test('a message sent mid-turn (queued_command) is reacted to on its own line, found by the size beat', async () => {
  const e = env();
  await e.event('PreToolUse');
  e.queued('q-1', 'also check the logs');
  e.d.beatOnce(); await e.d.inflight();
  assert.deepEqual(e.mine(), { [`${SID}~q-1#0`]: ['🔥'] });
});

test('machine input, slash commands, the ack "continue" and other seats get nothing', async () => {
  const e = env();
  await e.event('SessionStart');
  e.user('m-1', '[MSG from gm | high] (sent 0m ago) do a thing');
  e.user('m-2', '/compact');
  e.user('m-3', 'continue');
  e.user('m-4', '<task-notification>done</task-notification>');
  e.user('m-5', 'Check your inbox: python3 ~/orchestra/msg_store.py inbox --agent gm (HIGH from pm-x: build it)');
  e.user('m-6', 'Voice call ended: FYI, handled by Arturo: Shaw asked for the report');
  e.user('m-7', '[Arturo Voice]: New request from Shaw: build the review page');
  e.user('m-8', '[TEST probe] upload-name proof: reply ok');
  e.user('m-9', 'r112 live proof: one press on Send now (avatar-dev self-test, no action needed)');
  await e.event('UserPromptSubmit');
  await e.event('UserPromptSubmit', 'not-a-seat');
  assert.deepEqual(e.mine(), {});
  assert.equal(e.asked.length, 0);
});

test('the kill switch stops every reaction at once', async () => {
  const e = env();
  await e.event('SessionStart');
  mkdirSync(join(e.orch, 'state'), { recursive: true });
  writeFileSync(join(e.orch, 'state', 'react-decider.off'), '');
  e.user('u-1', 'ship it');
  await e.event('UserPromptSubmit');
  assert.deepEqual(e.mine(), {});
  assert.equal(e.log().at(-1)?.outcome, 'off');
});

test('an angry or upset message gets no reaction, whatever the model says', async () => {
  for (const [text, answer] of [['NO NOT RUNDAY I SAID MUSE', '😂'], ['FUCKING ASK IT NOW WHY DO I HAVE TO SAY IT AGAIN', '🫡'],
    ["Also, I've told you that you need to be more intentional with emoji use", '🙏']] as const) {
    const e = env(() => ({ emoji: answer, intent: 'work' }));
    await e.event('SessionStart');
    e.user('u-1', text);
    await e.event('UserPromptSubmit');
    assert.deepEqual(e.mine(), {}, text);
    const row = e.log().at(-1);
    assert.equal(row?.outcome, 'none'); assert.equal(row?.why, 'frustrated'); assert.equal(row?.raw, answer);
  }
  assert.equal(guard({ emoji: '😂', intent: 'laugh', confidence: 1, model: 'x', ms: 1 }, 'lol nice one').emoji, '😂');
  assert.ok(frustrated('what the fuck')); assert.ok(!frustrated('Ship it today please'));
  assert.ok(frustrated('ARTURO STILL DIVERTED TO GEMINI')); assert.ok(frustrated('I SAID MUSE'));
  assert.ok(!frustrated('THERES OUR SIGNAL BABY')); assert.ok(!frustrated('ASK FRIDAY/MUSE'));
  assert.ok(frustrated('how many times do I have to ask')); assert.ok(frustrated('you keep doing this'));
  assert.ok(!frustrated('I told the team about it'));
  assert.ok(frustrated('I’ve told you this already')); assert.ok(frustrated('IT STILL CAN’T CONNECT'));
  assert.equal(guard({ emoji: '🔥', intent: 'celebrate', confidence: 1, model: 'x', ms: 1 }, 'THERES OUR SIGNAL BABY').emoji, '🔥');
});

test('no reaction is the default: null, no answer, a throw, a bad emoji or an unsure one is none, logged', async () => {
  const cases: [() => Partial<Decision> | null, string | null][] = [
    [() => ({ emoji: null, intent: 'none' }), null], [() => null, 'no-answer'], [() => { throw new Error('model down'); }, 'error'],
    [() => ({ emoji: 'thumbs', intent: 'ack' }), null], [() => ({ emoji: '🔥', intent: 'celebrate', confidence: 0.5 }), null]];
  for (const [answer, fallback] of cases) {
    const e = env(answer as any);
    await e.event('SessionStart');
    e.user('u-1', 'we closed the deal');
    await e.event('UserPromptSubmit');
    assert.deepEqual(e.mine(), {});
    assert.equal(e.published.length, 0);
    const row = e.log().filter((r) => r.kind === 'decision' && r.pass === 1 && r.outcome === 'none').at(-1);
    assert.ok(row, JSON.stringify(e.log()));
    assert.equal(row.fallback, fallback);
    assert.ok(!existsSync(join(e.orch, 'state', 'react-decider', 'last', `${SID}.json`)), 'no hint without a reaction');
  }
});

test('guards the model cannot override: the palette, a bare ok for 👍/✅, a big ask for 🫡/👀', () => {
  const d = (emoji: string, confidence = 0.9): Decision => ({ emoji, intent: 'ack', confidence, model: 'x', ms: 1 });
  assert.deepEqual(guard(d('🎯'), 'exactly right, that is the fix'), { emoji: null, guarded: true, why: 'palette' });
  assert.equal(guard(d('🧠'), 'here is an idea').why, 'palette');
  assert.equal(guard(d('👍'), 'ok').emoji, '👍');
  assert.equal(guard(d('✅'), 'sounds good, go ahead').emoji, '✅');
  assert.equal(guard(d('👍'), 'Update').why, 'not-bare-ok');
  assert.equal(guard(d('✅'), 'Remove the entire conversion table').why, 'not-bare-ok');
  assert.equal(guard(d('🫡'), 'now rebuild the entire thing').why, 'not-big-ask');
  assert.equal(guard(d('🫡'), 'spin up a new project manager agent and have it investigate a kit integration with every client').emoji, '🫡');
  assert.equal(guard(d('🙏', 0.69), 'thanks so much').why, 'unsure');
  assert.equal(guard(d('🙏'), 'thanks so much', ['🙏', null]).why, 'repeat');
  assert.equal(guard(d('🙏'), 'thanks so much', [null, '🙏']).why, 'repeat');
  assert.ok(bareOk('OK!')); assert.ok(bareOk('yes, do it')); assert.ok(!bareOk('ok now deploy it')); assert.ok(!bareOk(''));
  assert.ok(!bareOk('done?')); assert.ok(!bareOk('ok?'));
  assert.equal(guard(d('❤'), 'love it').emoji, '❤️');
});

test("never the emoji he saw last: the previous one is named to the model, and a repeat is none", async () => {
  const e = env();
  await e.event('SessionStart');
  e.user('u-1', 'we closed the deal');
  await e.event('UserPromptSubmit');
  e.tick(5000);
  e.user('u-2', 'and the second one signed too');
  await e.event('UserPromptSubmit');
  assert.equal(e.asked[0].lastEmoji, null);
  assert.equal(e.asked[1].lastEmoji, '🔥');
  assert.deepEqual(e.asked[1].recent, ['we closed the deal']);
  assert.match(systemPrompt(e.asked[1]), /Never use the emoji he saw last \(🔥\)/);
  assert.deepEqual(e.mine(), { [`${SID}~u-1#0`]: ['🔥'] });          // the second 🔥 in a row: none
  assert.equal(e.log().at(-1)?.why, 'repeat');
});

test('never the emoji he just saw from ANOTHER seat either (he reads every seat)', async () => {
  const e = env(undefined, { [SID]: 'gm', 'sess-2222': 'pm-x' });
  const x = e.seat('sess-2222');
  await e.event('SessionStart');
  await x.event('SessionStart');
  e.user('u-1', 'we closed the deal');
  await e.event('UserPromptSubmit');
  e.tick(5000);
  x.user('x-1', 'and the second one signed too');
  await x.event('UserPromptSubmit');
  assert.deepEqual(e.mine(), { [`${SID}~u-1#0`]: ['🔥'] });
  assert.deepEqual(e.mine('pm-x'), {});
  assert.equal(e.log().at(-1)?.agent, 'pm-x');
  assert.equal(e.log().at(-1)?.why, 'repeat');
});

test('the prompt makes no reaction the default', () => {
  const p = systemPrompt({ agent: 'gm', text: 'x', recent: [], lastEmoji: null });
  assert.match(p, /Most messages get NO reaction: answer null/);
  assert.doesNotMatch(p, /React to EVERY message/);
});

test('turn end swaps a working reaction for an outcome once; an outcome reaction and the agent\'s own are kept', async () => {
  const e = env((i) => (i.reply !== undefined ? { emoji: '✅', intent: 'celebrate' } : { emoji: '👀', intent: 'work' }));
  await e.event('SessionStart');
  e.user('u-1', 'spin up a new agent for the billing project and research every provider we could use for it');
  await e.event('UserPromptSubmit');
  assert.deepEqual(e.mine(), { [`${SID}~u-1#0`]: ['👀'] });
  e.reply('a-1', 'Deployed and verified: 3/3 health.');
  await e.event('Stop');
  assert.deepEqual(e.mine(), { [`${SID}~u-1#0`]: ['✅'] });
  await e.event('Stop');                              // a second Stop: no second pass
  assert.equal(e.asked.length, 2);

  // the agent reacted itself (orchestra react) before the turn ended: never overwritten
  e.tick(5000);
  e.user('u-2', 'and then go through the whole API surface and list every route that has no test at all');
  await e.event('UserPromptSubmit');
  assert.deepEqual(e.mine()[`${SID}~u-2#0`], ['👀']);
  e.store.toggle({ surface: 'agent-chat', conv: 'gm', ref: `${SID}~u-2#0`, reactor: { kind: 'agent', id: 'gm' } }, '🤝');
  e.reply('a-2', 'Done.');
  await e.event('Stop');
  assert.deepEqual(e.mine()[`${SID}~u-2#0`], ['🤝']);
});

test('the same words again within two minutes (a queued copy logged later as a turn) get one reaction', async () => {
  const e = env();
  await e.event('PreToolUse');
  e.queued('q-1', 'restart the gateway');
  e.d.beatOnce(); await e.d.inflight();
  e.user('u-1', 'restart the gateway');
  await e.event('UserPromptSubmit');
  assert.deepEqual(Object.keys(e.mine()), [`${SID}~q-1#0`]);
});

test('a turn-end swap never lands the emoji he saw on the message before', async () => {
  const e = env((i) => (i.reply !== undefined ? { emoji: '✅', intent: 'celebrate' }
    : i.text === 'ok' ? { emoji: '✅', intent: 'ack' } : { emoji: '👀', intent: 'work' }));
  await e.event('SessionStart');
  e.user('u-1', 'ok');
  await e.event('UserPromptSubmit');
  e.tick(5000);
  e.user('u-2', 'spin up a new agent for the billing project and research every provider we could use for it');
  await e.event('UserPromptSubmit');
  e.reply('a-2', 'Done: agent up, research in the doc.');
  await e.event('Stop');
  assert.deepEqual(e.mine(), { [`${SID}~u-1#0`]: ['✅'], [`${SID}~u-2#0`]: ['👀'] });
  assert.equal(e.log().filter((r) => r.pass === 2).at(-1)?.outcome, 'kept');
});

test('a turn-end swap never lands an emoji that landed after its message (a mid-turn ok, another seat, a sibling swap)', async () => {
  const BIG = 'spin up a new agent for the billing project and research every provider we could use for it';
  const BIG2 = 'and then go through the whole API surface and list every route that has no test at all';
  const answer = (i: DecideInput): Partial<Decision> => i.reply !== undefined ? { emoji: '✅', intent: 'celebrate' }
    : i.text === 'ok' ? { emoji: '✅', intent: 'ack' } : i.text === BIG2 ? { emoji: '🫡', intent: 'work' } : { emoji: '👀', intent: 'work' };
  // mid-turn "ok" on the same seat gets ✅; the long ask's swap to ✅ is refused
  const e = env(answer);
  await e.event('SessionStart');
  e.user('u-1', BIG);
  await e.event('UserPromptSubmit');
  e.tick(2000);
  e.queued('q-1', 'ok');
  e.d.beatOnce(); await e.d.inflight();
  e.reply('a-1', 'Done: agent up, research in the doc.');
  await e.event('Stop');
  assert.deepEqual(e.mine(), { [`${SID}~u-1#0`]: ['👀'], [`${SID}~q-1#0`]: ['✅'] });
  // another seat's ✅ after the message counts too
  const x = env(answer, { [SID]: 'gm', 'sess-2222': 'pm-x' });
  const other = x.seat('sess-2222');
  await x.event('SessionStart'); await other.event('SessionStart');
  x.user('u-1', BIG);
  await x.event('UserPromptSubmit');
  x.tick(2000);
  other.user('o-1', 'ok');
  await other.event('UserPromptSubmit');
  x.reply('a-1', 'Done.');
  await x.event('Stop');
  assert.deepEqual(x.mine(), { [`${SID}~u-1#0`]: ['👀'] });
  // two working reactions in one turn: one swaps, the other keeps its emoji
  const y = env(answer);
  await y.event('SessionStart');
  y.user('u-1', BIG);
  await y.event('UserPromptSubmit');
  y.tick(2000);
  y.queued('q-2', BIG2);
  y.d.beatOnce(); await y.d.inflight();
  y.reply('a-1', 'Both done.');
  await y.event('Stop');
  const got = Object.values(y.mine()).map((v) => v[0]);
  assert.equal(got.filter((v) => v === '✅').length, 1, JSON.stringify(y.mine()));
});

test('a low-confidence swap keeps the reaction; a model error is one log row; no reaction clears an old hint', async () => {
  const BIG = 'spin up a new agent for the billing project and research every provider we could use for it';
  const e = env((i) => (i.reply !== undefined ? { emoji: '✅', intent: 'celebrate', confidence: 0.4 } : { emoji: '👀', intent: 'work' }));
  await e.event('SessionStart');
  e.user('u-1', BIG);
  await e.event('UserPromptSubmit');
  e.reply('a-1', 'Done.');
  await e.event('Stop');
  assert.deepEqual(e.mine(), { [`${SID}~u-1#0`]: ['👀'] });
  const hintFile = join(e.orch, 'state', 'react-decider', 'last', `${SID}.json`);
  assert.ok(existsSync(hintFile));
  const f = env(() => { throw new Error('model down'); });
  await f.event('SessionStart');
  f.user('u-1', 'we closed the deal');
  await f.event('UserPromptSubmit');
  const rows = f.log().filter((r) => r.kind === 'decision');
  assert.equal(rows.length, 1); assert.equal(rows[0].outcome, 'none'); assert.equal(rows[0].error, 'model down');
  // e's next message gets no reaction: the 👀 hint from the last one is gone
  e.tick(5000);
  e.user('u-2', 'what time is it there');
  const before = e.asked.length;
  await e.event('UserPromptSubmit');
  assert.equal(e.asked.length, before + 1);
  assert.ok(!existsSync(hintFile));
});

test('a message with a secret never reaches the model, nor rides as context, and gets no reaction', async () => {
  const e = env();
  await e.event('SessionStart');
  e.user('u-1', 'the github token is ghp_SENTINELabcdefghijklmnopqrstuvwxyz0123');  // pragma: allowlist secret
  await e.event('UserPromptSubmit');
  e.tick(5000);
  e.user('u-2', 'my verification code 482913');
  await e.event('UserPromptSubmit');
  e.tick(5000);
  e.user('u-3', 'ok now deploy it');
  await e.event('UserPromptSubmit');
  assert.equal(e.asked.length, 1);                               // only the third message went to the model
  assert.ok(!JSON.stringify(e.asked).includes('SENTINEL') && !JSON.stringify(e.asked).includes('482913'));
  assert.deepEqual(e.mine(), { [`${SID}~u-3#0`]: ['🔥'] });
  assert.deepEqual(e.log().filter((r) => r.fallback === 'sensitive').map((r) => r.outcome), ['none', 'none']);
  assert.ok(sensitive('password: hunter22')); assert.ok(!sensitive('deploy the build at 10:30'));
});

test('no message text is logged', async () => {
  const e = env();
  await e.event('SessionStart');
  e.user('u-1', 'the secret plan is SENTINEL-WORDS-123');
  await e.event('UserPromptSubmit');
  assert.ok(!readFileSync(join(e.orch, 'logs', 'react-decider.jsonl'), 'utf-8').includes('SENTINEL'));
});

test('reactable: only a person\'s user text with a ref', () => {
  assert.ok(reactable({ kind: 'text', role: 'user', ref: 'r', text: 'hi' }));
  assert.ok(!reactable({ kind: 'text', role: 'user', text: 'hi' }));
  assert.ok(!reactable({ kind: 'text', role: 'assistant', ref: 'r', text: 'hi' }));
  assert.ok(!reactable({ kind: 'text', role: 'user', ref: 'r', text: 'hi', voice_said: true }));
  assert.ok(!reactable({ kind: 'text', role: 'user', ref: 'r', text: 'Continue.' }));
  assert.ok(!reactable({ kind: 'text', role: 'user', ref: 'r', text: 'Check your inbox: python3 x inbox --agent gm' }));
  assert.ok(reactable({ kind: 'text', role: 'user', ref: 'r', text: 'check your inbox when you can, thanks' }));
});

test('parseDecision: JSON, a wrapped object, and "null" spelled as text', () => {
  assert.equal(parseDecision('{"emoji":"🔥","intent":"celebrate","confidence":0.9}', 'm', 1)?.emoji, '🔥');
  assert.equal(parseDecision('```json\n{"emoji":"null","intent":"none","confidence":0.2}\n```', 'm', 1)?.emoji, null);
  assert.equal(parseDecision('nope', 'm', 1), null);
  assert.equal(parseDecision('{"emoji":"👍","intent":"weird","confidence":7}', 'm', 1)?.confidence, 1);
});

function keyDir(): string {
  const orch = testTmpDir('react-keys-');
  writeFileSync(join(orch, '.env.secrets'), 'OPENAI_API_KEY=fake-openai\nGEMINI_API_KEY="fake-gemini"\n');  // pragma: allowlist secret
  return orch;
}
const reply = (body: unknown, delay = 0): Promise<Response> =>
  new Promise((r) => setTimeout(() => r(new Response(JSON.stringify(body), { status: 200 })), delay));
const oa = (emoji: string) => ({ choices: [{ message: { content: JSON.stringify({ emoji, intent: 'ack', confidence: 0.8 }) } }] });
const gm = (emoji: string) => ({ candidates: [{ content: { parts: [{ text: JSON.stringify({ emoji, intent: 'ack', confidence: 0.7 }) }] } }] });
const INPUT: DecideInput = { agent: 'gm', text: 'thanks!', recent: [], lastEmoji: null };

test('model: the primary answers first; the hedge wins when the primary is slow; both down = null', async () => {
  const orch = keyDir();
  const fast: typeof fetch = (async (url: any) => (String(url).includes('openai') ? reply(oa('🙏'), 5) : reply(gm('❤️'), 5))) as any;
  assert.equal((await modelDecider(orch, fast, 50, 1000)(INPUT))?.emoji, '🙏');
  const slow: typeof fetch = (async (url: any) => (String(url).includes('openai') ? reply(oa('🙏'), 400) : reply(gm('❤️'), 5))) as any;
  const d = await modelDecider(orch, slow, 50, 1000)(INPUT);
  assert.equal(d?.emoji, '❤️'); assert.equal(d?.model, 'gemini-3.5-flash-lite');
  const down: typeof fetch = (async () => new Response('x', { status: 500 })) as any;
  assert.equal(await modelDecider(orch, down, 50, 1000)(INPUT), null);
});
