/**
 * The react decider (services/react-decider.ts): one reaction per operator message at pickup, never on machine input,
 * never a joke on a frustrated message, a turn-end swap of a working reaction only, a kill switch, and the model call's
 * hedge (services/react-decider-model.ts). A temp data dir, a real ReactionStore, a fake model; no timers but the
 * model's own.
 *
 * Run: ORCHESTRA_CONFIG=../orchestra.example.toml npx tsx --test src/services/react-decider.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, writeFileSync, appendFileSync, readFileSync, existsSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';
import { ReactionStore, type ReactionChange } from '../lib/reactions-store.js';
import { startReactDecider, frustrated, guard, reactable, sensitive, FALLBACK, type Decide, type DecideInput, type Decision } from './react-decider.js';
import { modelDecider, parseDecision, systemPrompt } from './react-decider-model.js';

const SID = 'sess-1111';
const T0 = Date.parse('2026-12-09T02:00:00.000Z');

function env(answer: (i: DecideInput) => Partial<Decision> | null = () => ({ emoji: '🫡', intent: 'work' })) {
  const orch = mkdtempSync(join(tmpdir(), 'react-decider-'));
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
    ownerOf: (sid) => (sid === SID ? 'gm' : null),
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
  const mine = () => Object.fromEntries(Object.entries(store.list('agent-chat', 'gm'))
    .map(([ref, rs]) => [ref, rs.filter((r) => r.reactor.kind === 'agent' && r.reactor.id === 'gm').map((r) => r.emoji)]));
  const log = () => existsSync(join(orch, 'logs', 'react-decider.jsonl'))
    ? readFileSync(join(orch, 'logs', 'react-decider.jsonl'), 'utf-8').trim().split('\n').map((l) => JSON.parse(l)) : [];
  return { orch, d, store, published, asked, event, user, queued, reply, mine, log, transcript,
    tick: (ms: number) => { clock += ms; } };
}

test('one reaction per operator message, as the agent, on the message the chat draws (its ref)', async () => {
  const e = env();
  await e.event('SessionStart');                      // first sight: the old backlog is never reacted to
  e.user('u-1', 'deploy the new build to staging');
  await e.event('UserPromptSubmit');
  await e.event('PreToolUse');                        // more hook events, same message: still one decision
  e.d.beatOnce(); await e.d.inflight();
  assert.deepEqual(e.mine(), { [`${SID}~u-1#0`]: ['🫡'] });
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
  const e = env(() => ({ emoji: '👀', intent: 'work' }));
  await e.event('PreToolUse');
  e.queued('q-1', 'also check the logs');
  e.d.beatOnce(); await e.d.inflight();
  assert.deepEqual(e.mine(), { [`${SID}~q-1#0`]: ['👀'] });
});

test('machine input, slash commands, the ack "continue" and other seats get nothing', async () => {
  const e = env();
  await e.event('SessionStart');
  e.user('m-1', '[MSG from gm | high] (sent 0m ago) do a thing');
  e.user('m-2', '/compact');
  e.user('m-3', 'continue');
  e.user('m-4', '<task-notification>done</task-notification>');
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

test('a frustrated message always gets a reaction that takes it seriously, never a joke', async () => {
  const e = env(() => ({ emoji: '😂', intent: 'laugh' }));
  await e.event('SessionStart');
  e.user('u-1', 'NO NOT RUNDAY I SAID MUSE');
  await e.event('UserPromptSubmit');
  assert.deepEqual(e.mine(), { [`${SID}~u-1#0`]: ['🙏'] });
  assert.equal(e.log().at(-1)?.guarded, true);
  const n = env(() => ({ emoji: null, intent: 'work' }));      // the model says nothing on an angry order: 🫡
  await n.event('SessionStart');
  n.user('u-1', 'FUCKING ASK IT NOW WHY DO I HAVE TO SAY IT AGAIN');
  await n.event('UserPromptSubmit');
  assert.deepEqual(n.mine(), { [`${SID}~u-1#0`]: ['🫡'] });
  assert.equal(guard({ emoji: '🔥', intent: 'work', confidence: 1, model: 'x', ms: 1 }, 'WHY IS THIS STILL BROKEN').emoji, '🫡');
  assert.equal(guard({ emoji: '😂', intent: 'laugh', confidence: 1, model: 'x', ms: 1 }, 'lol nice one').emoji, '😂');
  assert.ok(frustrated('what the fuck')); assert.ok(!frustrated('Ship it today please'));
  assert.ok(frustrated('ARTURO STILL DIVERTED TO GEMINI')); assert.ok(frustrated('I SAID MUSE'));
  assert.ok(!frustrated('THERES OUR SIGNAL BABY')); assert.ok(!frustrated('ASK FRIDAY/MUSE'));
  assert.equal(guard({ emoji: '🔥', intent: 'celebrate', confidence: 1, model: 'x', ms: 1 }, 'THERES OUR SIGNAL BABY').emoji, '🔥');
});

test("the agent's previous emoji is named to the model, so it does not repeat", async () => {
  const e = env();
  await e.event('SessionStart');
  e.user('u-1', 'fix the login bug');
  await e.event('UserPromptSubmit');
  e.tick(5000);
  e.user('u-2', 'and the signup bug');
  await e.event('UserPromptSubmit');
  assert.equal(e.asked[0].lastEmoji, null);
  assert.equal(e.asked[1].lastEmoji, '🫡');
  assert.deepEqual(e.asked[1].recent, ['fix the login bug']);
  assert.match(systemPrompt(e.asked[1]), /previous message \(🫡\)/);
});

test('turn end swaps a working reaction for an outcome once; an outcome reaction and the agent\'s own are kept', async () => {
  const e = env((i) => (i.reply !== undefined ? { emoji: '✅', intent: 'celebrate' } : { emoji: '👀', intent: 'work' }));
  await e.event('SessionStart');
  e.user('u-1', 'check the deploy');
  await e.event('UserPromptSubmit');
  e.reply('a-1', 'Deployed and verified: 3/3 health.');
  await e.event('Stop');
  assert.deepEqual(e.mine(), { [`${SID}~u-1#0`]: ['✅'] });
  await e.event('Stop');                              // a second Stop: no second pass
  assert.equal(e.asked.length, 2);

  // the agent reacted itself (orchestra react) before the turn ended: never overwritten
  e.tick(5000);
  e.user('u-2', 'and check the API');
  await e.event('UserPromptSubmit');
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

test('no answer, a timeout, a throw or a null from the model is 👀, never nothing, and logged as a fallback', async () => {
  for (const answer of [() => null, () => { throw new Error('model down'); }, () => ({ emoji: null, intent: 'ack' })]) {
    const e = env(answer as any);
    await e.event('SessionStart');
    e.user('u-1', 'hello there');
    await e.event('UserPromptSubmit');
    assert.deepEqual(e.mine(), { [`${SID}~u-1#0`]: [FALLBACK] });
    const row = e.log().filter((r) => r.kind === 'decision' && r.outcome === 'reacted').at(-1);
    assert.ok(row?.fallback, JSON.stringify(row));
  }
});

test('a message with a secret never reaches the model, nor rides as context; it still gets 👀', async () => {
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
  assert.equal(e.mine()[`${SID}~u-1#0`]?.[0], '👀');
  assert.equal(e.mine()[`${SID}~u-2#0`]?.[0], '👀');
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
});

test('parseDecision: JSON, a wrapped object, and "null" spelled as text', () => {
  assert.equal(parseDecision('{"emoji":"🔥","intent":"celebrate","confidence":0.9}', 'm', 1)?.emoji, '🔥');
  assert.equal(parseDecision('```json\n{"emoji":"null","intent":"none","confidence":0.2}\n```', 'm', 1)?.emoji, null);
  assert.equal(parseDecision('nope', 'm', 1), null);
  assert.equal(parseDecision('{"emoji":"👍","intent":"weird","confidence":7}', 'm', 1)?.confidence, 1);
});

function keyDir(): string {
  const orch = mkdtempSync(join(tmpdir(), 'react-keys-'));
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
