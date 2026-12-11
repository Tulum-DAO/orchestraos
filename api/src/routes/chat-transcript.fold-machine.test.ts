/**
 * A reply in a turn that hidden machine mail opened folds with that turn's work (gm msg_ef4b8289, 12-11: "pm-glenn is now
 * set to hand over... Nothing for you to do." drew as a reply bubble under a hidden bg-arm-fleet notice). The server
 * stamps `fold: "machine"` on those replies (items and render_items); the web and iOS draw them in the work strip.
 * A turn a person, seat mail, a Stop-hook line or the promote wake opened keeps its replies as they were.
 *
 * Run: npx tsx --test src/routes/chat-transcript.fold-machine.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync } from 'fs';
import { join } from 'path';

const dir = testTmpDir('fold-machine-');
mkdirSync(join(dir, 'state'), { recursive: true });
process.env.ORCHESTRA_DIR = dir;
process.env.HOME = join(dir, 'home');
process.env.MSG_DB_PATH = join(dir, 'no-tasks.db');
if (!process.env.ORCHESTRA_CONFIG) {
  process.env.ORCHESTRA_CONFIG = join(new URL('../../..', import.meta.url).pathname, 'orchestra.example.toml');
}
writeFileSync(join(dir, 'registry.json'), JSON.stringify({ agents: { gm: {}, 'peer-dev': {} } }));
const { normalizeTranscript } = await import('./chat-transcript.js');

const T = (s: number) => `2026-12-11T01:${String(10 + Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}.000Z`;
const user = (uuid: string, s: number, text: string) =>
  JSON.stringify({ type: 'user', uuid, timestamp: T(s), message: { role: 'user', content: text } });
const said = (uuid: string, s: number, text: string) => JSON.stringify({
  type: 'assistant', uuid, timestamp: T(s), message: { id: `m-${uuid}`, role: 'assistant', content: [{ type: 'text', text }] } });
const tool = (uuid: string, s: number) => JSON.stringify({
  type: 'assistant', uuid, timestamp: T(s),
  message: { id: `m-${uuid}`, role: 'assistant', content: [{ type: 'tool_use', id: `t-${uuid}`, name: 'Bash', input: { command: 'ls' } }] } });
const mail = (from: string, subject: string) => `[MSG from ${from} | low] (sent 0m ago) ${subject} — Read /tmp/agent-msg-x.md and act on it.`;
/** The line the router typed into gm's pane at 2026-12-11T01:15:17Z, install path neutral (#893). */
const BG_ARM = "[MSG from bg-arm-fleet | low] (sent 0m ago) [bg-arm-fleet] armed=1 refused=0 — Read /tmp/agent-msg-msg_6bf5850b_51711397.md and act on it. To reply: python3 /opt/orchestra/msg_store.py send --from YOUR_AGENT_ID --to bg-arm-fleet --type reply --subject 're: [bg-arm-fleet] armed=1 refused=0' --body 'your reply'";
const GM_REPLY = 'pm-demo is now set to hand over to a fresh copy of itself when its memory fills up. Nothing for you to do.';

const run = () => normalizeTranscript([
  user('p1', 0, 'hand everything on the client to pm-demo'), said('p2', 5, 'Asked runday to send it all.'),
  user('d1', 10, BG_ARM), tool('d2', 11), said('d3', 12, GM_REPLY),
  user('h1', 20, 'and the invoice?'), said('h2', 21, 'Checking.'),
  user('h3', 22, 'Stop hook feedback: Self-audit: your last turn ended without the answer.'), said('h4', 23, 'Invoice sent.'),
  user('s1', 30, mail('peer-dev', 'please look at the build')), said('s2', 31, 'Looked: the build is green.'),
  user('x1', 40, mail('disk-guard', '[disk-guard] root 93% used')), said('x2', 41, 'Disk noted.'),
], 'gm', 'sid', 500, false, true);

const foldOf = (items: any[], text: string) => {
  const it = items.find((i: any) => (i.kind === 'text' || i.kind === 'assistant') && i.text === text);
  assert.ok(it, `${text} is still in the log`);
  return it.fold ?? null;
};

test("the reply in the turn Shaw's bg-arm-fleet notice opened folds, in items and render_items", () => {
  const env = run();
  assert.equal(foldOf(env.items, GM_REPLY), 'machine');
  assert.equal(foldOf(env.render_items, GM_REPLY), 'machine');
  assert.equal(foldOf(env.items, 'Disk noted.'), 'machine');
});

test("a person's turn, a seat's mail and a Stop-hook line keep their replies as they were", () => {
  const env = run();
  for (const t of ['Asked runday to send it all.', 'Checking.', 'Invoice sent.', 'Looked: the build is green.']) {
    assert.equal(foldOf(env.items, t), null, t);
    assert.equal(foldOf(env.render_items, t), null, t);
  }
});

test('a machine turn that also carried a person\'s or a seat\'s line keeps its replies; a queued wake opens no fold', async () => {
  const { foldMachineTurns } = await import('./chat-transcript.js');
  const t = (uuid: string, role: string, text: string, extra: Record<string, unknown> = {}) => ({ kind: 'text', role, text, uuid, ...extra });
  const out = foldMachineTurns([
    t('w1', 'user', '', { wake: 'beat' }), t('a1', 'assistant', 'noted'),
    t('w2', 'user', '', { wake: 'beat' }), t('m1', 'user', 'also check the invoice', { mid_turn: true }), t('a2', 'assistant', 'Invoice checked.'),
    t('w3', 'user', '', { wake: 'beat', queued: true }), t('a3', 'assistant', 'still on his ask'),
    t('w4', 'user', '', { wake: 'promote' }), t('a4', 'assistant', 'the answer he was owed'),
  ]);
  assert.deepEqual(out.filter((i: any) => i.role === 'assistant').map((i: any) => [i.text, i.fold ?? null]), [
    ['noted', 'machine'], ['Invoice checked.', null], ['still on his ask', null], ['the answer he was owed', null]]);
});

test('a Stop-hook line continues the turn before it, folded or not; a job notice inside a machine turn keeps the fold', async () => {
  const { foldMachineTurns } = await import('./chat-transcript.js');
  const t = (uuid: string, role: string, text: string, extra: Record<string, unknown> = {}) => ({ kind: 'text', role, text, uuid, ...extra });
  const out = foldMachineTurns([
    t('w1', 'user', '', { wake: 'beat' }), t('a1', 'assistant', 'noted'),
    t('h1', 'user', '', { wake: 'beat', hook: true }), t('a2', 'assistant', 'still about the notice'),
    t('w2', 'user', '', { wake: 'beat' }), t('n1', 'user', '<task-notification>done</task-notification>', { mid_turn: true, machine: 'task' }),
    t('a3', 'assistant', 'job done, notice handled'),
    t('p1', 'user', 'his ask'), t('a4', 'assistant', 'answer to him'),
    t('h2', 'user', '', { wake: 'beat', hook: true }), t('a5', 'assistant', 'more of his answer'),
  ]);
  assert.deepEqual(out.filter((i: any) => i.role === 'assistant').map((i: any) => [i.text, i.fold ?? null]), [
    ['noted', 'machine'], ['still about the notice', 'machine'], ['job done, notice handled', 'machine'],
    ['answer to him', null], ['more of his answer', null]]);
});

test('with no person turn in the log the newest reply is drawn (never folded), as the server has always drawn it', () => {
  const env = normalizeTranscript([
    user('d1', 10, BG_ARM), said('d2', 11, 'first notice handled'),
    user('d3', 20, mail('disk-guard', '[disk-guard] root 93% used')), said('d4', 21, 'Disk noted.'),
  ], 'zz-fold-quiet', 'sid', 500, false, true);
  assert.equal(foldOf(env.items, 'first notice handled'), 'machine');
  assert.equal(foldOf(env.items, 'Disk noted.'), null, 'the newest reply is the one drawn when no person turn exists');
});
