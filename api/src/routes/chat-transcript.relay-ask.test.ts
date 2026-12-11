/**
 * Shaw's words relayed to a seat (an Arturo voice question or task, an ask through ChatGPT or the Grok bot) are drawn as
 * ONE line in his words, labelled with the relay (`via`), never as relay plumbing (gm msg_d334479b, msg_c137d622,
 * 12-11). The ask is the mail's subject with the relay's own tag taken off. Arturo's telemetry, an unverified caller and
 * a relay's reply to a seat stay hidden, as #893 ruled. His relayed turn is his: its replies never fold.
 *
 * Run: npx tsx --test src/routes/chat-transcript.relay-ask.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync } from 'fs';
import { join } from 'path';

const dir = testTmpDir('relay-ask-');
mkdirSync(join(dir, 'state'), { recursive: true });
process.env.ORCHESTRA_DIR = dir;
process.env.HOME = join(dir, 'home');
process.env.MSG_DB_PATH = join(dir, 'no-tasks.db');
if (!process.env.ORCHESTRA_CONFIG) {
  process.env.ORCHESTRA_CONFIG = join(new URL('../../..', import.meta.url).pathname, 'orchestra.example.toml');
}
writeFileSync(join(dir, 'registry.json'), JSON.stringify({ agents: { gm: {}, 'peer-dev': {} } }));
const { normalizeTranscript } = await import('./chat-transcript.js');
const { relayAsk } = await import('../lib/audience.js');

const T = (s: number) => `2026-12-11T09:${String(10 + Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}.000Z`;
const user = (uuid: string, s: number, text: string) =>
  JSON.stringify({ type: 'user', uuid, timestamp: T(s), message: { role: 'user', content: text } });
const said = (uuid: string, s: number, text: string) => JSON.stringify({
  type: 'assistant', uuid, timestamp: T(s), message: { id: `m-${uuid}`, role: 'assistant', content: [{ type: 'text', text }] } });
const queuedLine = (uuid: string, s: number, text: string) => JSON.stringify({
  type: 'attachment', uuid, timestamp: T(s), attachment: { type: 'queued_command', prompt: text, origin: { kind: 'human' } } });
/** The router's line, as message-router.py types it (install path neutral). */
const mail = (from: string, subject: string) =>
  `[MSG from ${from} | high] (sent 0m ago) ${subject} — Read /tmp/agent-msg-msg_1a2b3c4d_1.md and act on it. To reply: python3 /opt/orchestra/msg_store.py send --from YOUR_AGENT_ID --to ${from} --type reply --subject 're: x' --body 'your reply'`;

const VOICE = '[voice thread pill_th86jh3x call native-0471b8d5e301] Shaw asked whether I can message Muse and get a response';

const env = () => normalizeTranscript([
  user('p1', 0, 'start the build'), said('p2', 1, 'Started.'),
  user('v1', 10, mail('arturo', VOICE)), said('v2', 11, 'Muse answers; asking it now.\n\n⤷ quiet'),
  user('c1', 20, mail('chatgpt', 'Refresh the Orchestra OS ground truth doc')), said('c2', 21, 'Refreshed.'),
  user('g1', 30, mail('grok-bot', 'Shaw order: add an illustration to the deck')), said('g2', 31, 'Added.'),
  user('a1', 40, mail('arturo', 'Investigate the GPT Live pipeline')), said('a2', 41, 'Investigating.'),
  user('m1', 50, mail('arturo', 'ARTURO MISS native-2: Hey, A')), said('m2', 51, 'Miss logged.'),
  user('u1', 60, mail('arturo', '[unverified caller] Investigate the pipeline')), said('u2', 61, 'Checked who asked.'),
  user('r1', 70, mail('grok-bot', 're: Shaw: re-commission pm-x')), said('r2', 71, 'Noted the bot reply.'),
  user('s1', 80, mail('peer-dev', 'build report')), said('s2', 81, 'Read it.'),
  user('w1', 90, 'thanks'), said('w2', 91, 'Welcome.'),
], 'gm', 'sid', 500, false, true);

const userLines = (e: any) => e.items.filter((i: any) => i.kind === 'text' && i.role === 'user' && String(i.text ?? '').trim());

test("a relayed ask is one line in his words, labelled with the relay, in items and render_items", () => {
  const e = env();
  const want = [
    ['Shaw asked whether I can message Muse and get a response', 'arturo'],
    ['Refresh the Orchestra OS ground truth doc', 'chatgpt'],
    ['Shaw order: add an illustration to the deck', 'grok-bot'],
    ['Investigate the GPT Live pipeline', 'arturo'],
  ];
  for (const [text, via] of want) {
    const it = userLines(e).find((i: any) => i.text === text);
    assert.ok(it, `${via}: "${text}" is drawn`);
    assert.equal(it.via, via);
    assert.equal(it.machine, undefined, 'his words, not a machine card');
    const node = e.render_items.find((n: any) => n.kind === 'user' && n.text === text);
    assert.ok(node, `render node for ${text}`);
    assert.equal(node.via, via);
    assert.equal(node.machine, undefined);
  }
});

test('relay plumbing never reaches a client: no router line, no tag, no reply instructions', () => {
  const e = env();
  const s = JSON.stringify(e);
  for (const bit of ['[MSG from arturo', '[MSG from chatgpt', '[MSG from grok-bot', '[voice thread']) assert.ok(!s.includes(bit), bit);
  // A seat's mail keeps its router line (drawn as its card); a relayed ask carries none of it.
  for (const it of [...e.items, ...e.render_items].filter((i: any) => i.via)) {
    assert.ok(!/agent-msg-|msg_store\.py|To reply:/.test(String(it.text)), it.text);
  }
});

test("Arturo's telemetry, an unverified caller and a relay's reply stay hidden (#893)", () => {
  const texts = userLines(env()).map((i: any) => i.text);
  for (const hidden of ['ARTURO MISS', 'unverified caller', 'Investigate the pipeline', 're: Shaw']) {
    assert.ok(!texts.some((t: string) => t.includes(hidden)), hidden);
  }
  assert.ok(texts.some((t: string) => t.includes('build report')), "a seat's mail keeps its own line");
});

test('his relayed turn is his: its replies are for him and never fold, even on the quiet marker', () => {
  const e = env();
  const reply = e.items.find((i: any) => i.role === 'assistant' && i.text === 'Muse answers; asking it now.');
  assert.ok(reply);
  assert.equal(reply.fold, undefined);
  assert.equal(reply.audience, 'user');
});

test('a relayed ask typed in mid-turn is his line too', () => {
  const e = normalizeTranscript([
    user('p1', 0, 'start'), said('p2', 1, 'Working.'),
    queuedLine('q1', 2, mail('arturo', '[voice call native-9] Is the site up?')), said('p3', 3, 'Yes, it is up.'),
  ], 'gm', 'sid', 500, false, true);
  const it = userLines(e).find((i: any) => i.text === 'Is the site up?');
  assert.ok(it, 'the queued relay line is drawn as his words');
  assert.equal(it.via, 'arturo');
});

test('relayAsk: the ask and its relay, or null', () => {
  assert.deepEqual(relayAsk(mail('arturo', VOICE)), { via: 'arturo', ask: 'Shaw asked whether I can message Muse and get a response' });
  assert.deepEqual(relayAsk(mail('arturo', '[voice] Is it up?')), { via: 'arturo', ask: 'Is it up?' });
  assert.deepEqual(relayAsk(`[fwd from gm] ${mail('chatgpt', 'Muse messaging instructions')}`), { via: 'chatgpt', ask: 'Muse messaging instructions' });
  for (const line of [mail('arturo', 'ARTURO TEXT CANARY FAIL: x'), mail('arturo', '[unverified device] x'), mail('grok-bot', 'RE: x'),
    mail('inspiration-app', 'Weekly steal package 12-11'), mail('peer-dev', 'x'), mail('telegram', 'x'), mail('arturo', '[voice call c1] '),
    'plain words']) {
    assert.equal(relayAsk(line), null, line.slice(0, 60));
  }
});
