/**
 * No echo (lib/reaction-echo.ts, gm msg_0d00c659): the seat reacted 😎 to his message, so its reply "😎 The ..." is drawn
 * "The ...". A reply to a message with no reaction, an emoji inside the sentence, and an emoji-only reply are untouched.
 *
 * Run: ORCHESTRA_CONFIG=../orchestra.example.toml npx tsx --test src/lib/reaction-echo.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, readFileSync } from 'fs';
import { join } from 'path';
import { testTmpDir } from './testTmp.js';
import { ReactionStore } from './reactions-store.js';
import { stripReactionEchoes, storeReactedRefs, withoutLeadingCopies } from './reaction-echo.js';

const user = (ref: string, text = 'what is the status', extra: Record<string, unknown> = {}) =>
  ({ kind: 'text', role: 'user', ref, uuid: ref, text, ...extra });
const agent = (ref: string, text: string) => ({ kind: 'text', role: 'assistant', ref, uuid: ref, text });
const reacted = (pairs: Record<string, string> = {}) => () => new Map(Object.entries(pairs));

test('reaction 😎 + reply "😎 The ..." is drawn "The ..."', () => {
  const out = stripReactionEchoes([user('u1'), agent('a1', '😎 The deploy is live.')], 'gm', reacted({ u1: '😎' }));
  assert.equal(out[1].text, 'The deploy is live.');
});

test('a reply to a message with no reaction, or opening with ANOTHER emoji, is untouched', () => {
  const items = [user('u1'), agent('a1', '😎 The deploy is live.')];
  assert.equal(stripReactionEchoes(items, 'gm', reacted({ other: '😎' }))[1].text, '😎 The deploy is live.');
  assert.equal(stripReactionEchoes(items, 'gm', reacted()), items);
  assert.equal(stripReactionEchoes([user('u1'), agent('a1', '🚀 Shipped.')], 'gm', reacted({ u1: '😎' }))[1].text, '🚀 Shipped.');
});

test('an emoji mid-sentence, and an emoji glued to a word, are untouched', () => {
  const out = stripReactionEchoes([user('u1'), agent('a1', 'The deploy is live 😎 and healthy.')], 'gm', reacted({ u1: '😎' }));
  assert.equal(out[1].text, 'The deploy is live 😎 and healthy.');
  assert.equal(withoutLeadingCopies('😎-ish', '😎'), null);
});

test('every reply of a turn HE opened; a turn mail opened is left as written', () => {
  const out = stripReactionEchoes([user('u1'), agent('a1', '👀 Looking now.'), agent('a2', '👀, done: 3/3 healthy.'),
    user('m1', '[MSG from gm | high] (sent 0m ago) merged?'), agent('a3', '👀 Merged.')], 'gm', reacted({ u1: '👀', m1: '👀' }));
  assert.deepEqual(out.map((i) => i.text), ['what is the status', 'Looking now.', 'done: 3/3 healthy.',
    '[MSG from gm | high] (sent 0m ago) merged?', '👀 Merged.']);
});

test('a message sent mid-turn that the seat reacted to is the one the next replies answer', () => {
  const out = stripReactionEchoes([user('u1'), agent('a1', 'Working on it.'), user('q1', 'also the logs', { mid_turn: true }),
    agent('a2', '🫡 Checking the logs too.')], 'gm', reacted({ q1: '🫡' }));
  assert.equal(out[3].text, 'Checking the logs too.');
});

test("a seat's mail or an emptied beat line typed in mid-turn (continues_turn) keeps his turn and his message's echo strip (#1004)", () => {
  const out = stripReactionEchoes([user('u1'), agent('a1', 'Working on it.'),
    user('m1', '[MSG from peer-dev | high] (sent 0m ago) re: x', { continues_turn: true, machine: 'relay' }),
    user('b1', '', { continues_turn: true, wake: 'beat' }),
    agent('a2', '😎 Done, it is live.')], 'gm', reacted({ u1: '😎' }));
  assert.equal(out[4].text, 'Done, it is live.');
});

test('emoji-only reply kept; repeated copies and light punctuation go; FE0F counts, a skin tone does not', () => {
  assert.equal(withoutLeadingCopies('😎', '😎'), null);
  assert.equal(withoutLeadingCopies('😎 😎, Big win today', '😎'), 'Big win today');
  assert.equal(withoutLeadingCopies('❤️ Thanks', '❤'), 'Thanks');
  assert.equal(withoutLeadingCopies('❤ — Thanks', '❤️'), 'Thanks');
  assert.equal(withoutLeadingCopies('👍🏽 Sure', '👍'), null);
  assert.equal(withoutLeadingCopies('The plan', '😎'), null);
});

test("each strip is logged once per reply, never with text; the store lookup is the seat root's agent reactions only", () => {
  const orch = testTmpDir('echo-');
  mkdirSync(join(orch, 'state'), { recursive: true });
  const store = new ReactionStore(join(orch, 'state', 'reactions.db'));
  store.toggle({ surface: 'agent-chat', conv: 'gm', ref: 'u1', reactor: { kind: 'agent', id: 'gm' } }, '😎');
  store.toggle({ surface: 'agent-chat', conv: 'gm', ref: 'u2', reactor: { kind: 'user', id: 'operator' } }, '👍');
  const refs = storeReactedRefs(orch);
  assert.deepEqual([...refs('gm-g7')], [['u1', '😎']]);
  const items = [user('u1'), agent('a1', '😎 SECRET-WORDS here')];
  stripReactionEchoes(items, 'gm', refs, orch);
  stripReactionEchoes(items, 'gm', refs, orch);
  const log = readFileSync(join(orch, 'logs', 'react-decider.jsonl'), 'utf-8').trim().split('\n');
  assert.equal(log.length, 1);
  assert.equal(JSON.parse(log[0]).kind, 'echo-strip');
  assert.ok(!log[0].includes('SECRET'));
  assert.deepEqual([...storeReactedRefs(join(orch, 'nowhere'))('gm')], []);
});

test('both render lanes run the strip before anything is drawn (poll finishWindow, SSE tailer)', () => {
  const poll = readFileSync(new URL('../routes/chat-transcript.ts', import.meta.url), 'utf-8');
  const fw = poll.slice(poll.indexOf('function finishWindow('), poll.indexOf('return { items: windowed, render_items: buildRenderItems(windowed) };'));
  assert.match(fw, /windowed = stripReactionEchoes\(windowed, agentId, reactedRefs, ORCH_DIR\);\s*$/);
  const tail = readFileSync(new URL('../services/transcript-tail.ts', import.meta.url), 'utf-8');
  assert.match(tail, /env\.items = stampReplyTo\(env\.items, this\.agentId\);[\s\S]{0,200}env\.items = stripReactionEchoes\(env\.items, this\.agentId, TAIL_REACTED, dataDir\(\)\);/);
});
