/**
 * A turn that hidden machine mail opened folds with that turn's work ONLY when the seat ends its closing reply with the
 * line `⤷ quiet` (gm msg_aadb85bc, 12-11: a reply there can carry news for Shaw, e.g. "The VPS disk is 95% full", and
 * stays drawn). The server stamps `fold: "machine"` on a quiet turn's replies (items and render_items) and removes the
 * marker line from every reply; the web and iOS draw folded replies in the work strip (gm msg_ef4b8289).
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
const Q = (text: string) => `${text}\n\n⤷ quiet`;

const run = () => normalizeTranscript([
  user('p1', 0, 'hand everything on the client to pm-demo'), said('p2', 5, 'Asked runday to send it all.'),
  user('d1', 10, BG_ARM), tool('d2', 11), said('d3', 12, Q(GM_REPLY)),
  user('h1', 20, 'and the invoice?'), said('h2', 21, 'Checking.'),
  user('h3', 22, 'Stop hook feedback: Self-audit: your last turn ended without the answer.'), said('h4', 23, 'Invoice sent.'),
  user('s1', 30, mail('peer-dev', 'please look at the build')), said('s2', 31, 'Looked: the build is green.'),
  user('x1', 40, mail('disk-guard', '[disk-guard] root 93% used')), said('x2', 41, Q('Disk noted.')),
  user('y1', 50, mail('disk-guard', '[disk-guard] root 95% used')), said('y2', 51, 'The VPS disk is 95% full with 20 GB left.'),
], 'gm', 'sid', 500, false, true);

const foldOf = (items: any[], text: string) => {
  const it = items.find((i: any) => (i.kind === 'text' || i.kind === 'assistant') && i.text === text);
  assert.ok(it, `${text} is still in the log`);
  return it.fold ?? null;
};

test("a quiet reply in the turn Shaw's bg-arm-fleet notice opened folds, in items and render_items, marker removed", () => {
  const env = run();
  assert.equal(foldOf(env.items, GM_REPLY), 'machine');
  assert.equal(foldOf(env.render_items, GM_REPLY), 'machine');
  assert.equal(foldOf(env.items, 'Disk noted.'), 'machine');
  assert.ok(!JSON.stringify(env).includes('⤷ quiet'), 'the marker line is never sent to a client');
});

test('a reply with news in a machine-opened turn stays drawn (no marker, no fold)', () => {
  const env = run();
  assert.equal(foldOf(env.items, 'The VPS disk is 95% full with 20 GB left.'), null);
  assert.equal(foldOf(env.render_items, 'The VPS disk is 95% full with 20 GB left.'), null);
});

test("the marker in a person's turn is removed and never folds the reply", () => {
  const env = normalizeTranscript([
    user('p1', 0, 'anything new?'), said('p2', 1, Q('Nothing new.')),
  ], 'gm', 'sid', 500, false, true);
  assert.equal(foldOf(env.items, 'Nothing new.'), null);
  assert.ok(!JSON.stringify(env).includes('⤷ quiet'));
});

test('only an exact LAST line is the marker; a mention inside the text stays and draws', async () => {
  const { stripQuietMarker } = await import('./chat-transcript.js');
  assert.equal(stripQuietMarker('ok\n\n⤷ quiet\n'), 'ok');
  assert.equal(stripQuietMarker('ok\n⤷ quiet'), 'ok');
  assert.equal(stripQuietMarker('⤷ quiet'), '');
  assert.equal(stripQuietMarker('end with ⤷ quiet when idle'), null);
  assert.equal(stripQuietMarker('⤷ quiet\nthen news'), null);
  assert.equal(stripQuietMarker('ok\n⤷ quieter'), null);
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
    t('w1', 'user', '', { wake: 'beat' }), t('a1', 'assistant', 'noted\n⤷ quiet'),
    t('w2', 'user', '', { wake: 'beat' }), t('m1', 'user', 'also check the invoice', { mid_turn: true }), t('a2', 'assistant', 'Invoice checked.\n⤷ quiet'),
    t('w3', 'user', '', { wake: 'beat', queued: true }), t('a3', 'assistant', 'still on his ask\n⤷ quiet'),
    t('w4', 'user', '', { wake: 'promote' }), t('a4', 'assistant', 'the answer he was owed\n⤷ quiet'),
  ]);
  assert.deepEqual(out.filter((i: any) => i.role === 'assistant').map((i: any) => [i.text, i.fold ?? null]), [
    ['noted', 'machine'], ['Invoice checked.', null], ['still on his ask', null], ['the answer he was owed', null]]);
});

test('a Stop-hook line continues the turn before it, folded or not; a job notice inside a machine turn keeps the fold', async () => {
  const { foldMachineTurns } = await import('./chat-transcript.js');
  const t = (uuid: string, role: string, text: string, extra: Record<string, unknown> = {}) => ({ kind: 'text', role, text, uuid, ...extra });
  const out = foldMachineTurns([
    t('w1', 'user', '', { wake: 'beat' }), t('a1', 'assistant', 'noted\n⤷ quiet'),
    t('h1', 'user', '', { wake: 'beat', hook: true }), t('a2', 'assistant', 'still about the notice\n⤷ quiet'),
    t('w2', 'user', '', { wake: 'beat' }), t('n1', 'user', '<task-notification>done</task-notification>', { mid_turn: true, machine: 'task' }),
    t('a3', 'assistant', 'job done, notice handled\n⤷ quiet'),
    t('p1', 'user', 'his ask'), t('a4', 'assistant', 'answer to him'),
    t('h2', 'user', '', { wake: 'beat', hook: true }), t('a5', 'assistant', 'more of his answer\n⤷ quiet'),
  ]);
  assert.deepEqual(out.filter((i: any) => i.role === 'assistant').map((i: any) => [i.text, i.fold ?? null]), [
    ['noted', 'machine'], ['still about the notice', 'machine'], ['job done, notice handled', 'machine'],
    ['answer to him', null], ['more of his answer', null]]);
});

test('with no person turn in the log the newest reply is drawn (never folded), as the server has always drawn it', () => {
  const env = normalizeTranscript([
    user('d1', 10, BG_ARM), said('d2', 11, Q('first notice handled')),
    user('d3', 20, mail('disk-guard', '[disk-guard] root 93% used')), said('d4', 21, Q('Disk noted.')),
  ], 'zz-fold-quiet', 'sid', 500, false, true);
  assert.equal(foldOf(env.items, 'first notice handled'), 'machine');
  assert.equal(foldOf(env.items, 'Disk noted.'), null, 'the newest reply is the one drawn when no person turn exists');
});

test('a machine turn folds whole on a quiet closing reply, stays drawn on news, and an empty reply folds either way', async () => {
  const { foldMachineTurns } = await import('./chat-transcript.js');
  const t = (uuid: string, role: string, text: string, extra: Record<string, unknown> = {}) => ({ kind: 'text', role, text, uuid, ...extra });
  const out = foldMachineTurns([
    t('w1', 'user', '', { wake: 'beat' }), t('a1', 'assistant', 'Reading the notice.'), t('a2', 'assistant', 'nothing in it\n⤷ quiet'),
    t('w2', 'user', '', { wake: 'beat' }), t('b1', 'assistant', 'Reading the alarm.'), t('b2', 'assistant', ''),
    t('b3', 'assistant', 'The deploy failed: Shaw should know.'),
    t('w3', 'user', '', { wake: 'beat' }), t('c1', 'assistant', '  '),
  ]);
  assert.deepEqual(out.filter((i: any) => i.role === 'assistant').map((i: any) => [i.text, i.fold ?? null]), [
    ['Reading the notice.', 'machine'], ['nothing in it', 'machine'],
    ['Reading the alarm.', null], ['', 'machine'], ['The deploy failed: Shaw should know.', null],
    ['  ', 'machine']]);
});
