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
process.env.MSG_DB_PATH = join(dir, 'state', 'tasks.db');
{
  // ChatGPT / Grok bot mail is his words only when its stored row is an unsolicited relay (#902 ruling C).
  const Database = (await import('better-sqlite3')).default;
  const db = new Database(process.env.MSG_DB_PATH);
  db.exec('CREATE TABLE messages (id TEXT PRIMARY KEY, from_agent TEXT, subject TEXT, body TEXT, type TEXT, parent_id TEXT, metadata TEXT)');
  for (const [id, from, type, parent] of [['msg_fm_gpt', 'chatgpt', 'task', null], ['msg_fm_grok', 'grok-bot', 'task', null],
    ['msg_fm_gpt_reply', 'chatgpt', 'reply', 'msg_fm_seat']] as const) {
    db.prepare('INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?)').run(id, from, 'x', 'x', type, parent, '{}');
  }
  db.close();
}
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
const mail = (from: string, subject: string, id = 'x') => `[MSG from ${from} | low] (sent 0m ago) ${subject} — Read /tmp/agent-msg-${id}.md and act on it.`;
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

test('the quiet decision covers the whole continued turn: Stop-hook and queued continuations, and a marker-only reply', async () => {
  const { foldMachineTurns } = await import('./chat-transcript.js');
  const t = (uuid: string, role: string, text: string, extra: Record<string, unknown> = {}) => ({ kind: 'text', role, text, uuid, ...extra });
  const pick = (out: any[]) => out.filter((i: any) => i.role === 'assistant').map((i: any) => [i.text, i.fold ?? null]);
  // news, then a Stop hook, then a quiet closing reply: the whole turn folds (grok r1 on #896, order 1)
  assert.deepEqual(pick(foldMachineTurns([
    t('w1', 'user', '', { wake: 'beat' }), t('a1', 'assistant', 'looked at it'),
    t('h1', 'user', '', { wake: 'beat', hook: true }), t('a2', 'assistant', 'nothing else\n⤷ quiet'),
  ])), [['looked at it', 'machine'], ['nothing else', 'machine']]);
  // a quiet reply, then a Stop hook, then news: the turn's closing reply has news, nothing folds (order 2)
  assert.deepEqual(pick(foldMachineTurns([
    t('w1', 'user', '', { wake: 'beat' }), t('a1', 'assistant', 'nothing yet\n⤷ quiet'),
    t('h1', 'user', '', { wake: 'beat', hook: true }), t('a2', 'assistant', 'The deploy failed.'),
  ])), [['nothing yet', null], ['The deploy failed.', null]]);
  // narration, a tool call, then a reply that is ONLY the marker (Claude r1 on #896)
  assert.deepEqual(pick(foldMachineTurns([
    t('w1', 'user', '', { wake: 'beat' }), t('a1', 'assistant', 'Reading the notice.'),
    { kind: 'tool', id: 'x', name: 'Bash' }, t('a2', 'assistant', '⤷ quiet'),
  ])), [['Reading the notice.', 'machine'], ['', 'machine']]);
  // a queued wake in the middle of the turn: decided by the turn's closing reply after it
  assert.deepEqual(pick(foldMachineTurns([
    t('w1', 'user', '', { wake: 'beat' }), t('a1', 'assistant', 'Reading it.'),
    t('q1', 'user', '', { wake: 'beat', queued: true }), t('a2', 'assistant', 'both handled\n⤷ quiet'),
  ])), [['Reading it.', 'machine'], ['both handled', 'machine']]);
  // an EARLIER reply marked, the closing reply not: drawn
  assert.deepEqual(pick(foldMachineTurns([
    t('w1', 'user', '', { wake: 'beat' }), t('a1', 'assistant', 'first pass\n⤷ quiet'), t('a2', 'assistant', 'Actually: disk 95%.'),
  ])), [['first pass', null], ['Actually: disk 95%.', null]]);
});

test('CRLF and trailing space around the marker; a reaction answer with the marker is still a wake answer', async () => {
  const { stripQuietMarker, markWakeReplies } = await import('./chat-transcript.js');
  assert.equal(stripQuietMarker('ok\r\n\r\n⤷ quiet \r\n'), 'ok');
  const out = markWakeReplies([{ kind: 'text', role: 'user', text: '', reaction_wake: true }, { kind: 'text', role: 'assistant', text: '👍\n⤷ quiet' }]);
  assert.ok(out[1].wake_reply, 'the emoji answer is recognised under the marker');
});

test("a seat's mail and a job notice fold on a quiet closing reply; the seat's own line stays drawn (gm msg_20fd1494)", () => {
  const CARD = '[DECISION ANSWERED apr_1 by shaw] Merge it? -> Yes';
  const JOB = '<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n</task-notification>';
  const env = normalizeTranscript([
    user('p1', 0, 'start the build'), said('p2', 1, 'Started.'),
    user('s1', 10, mail('peer-dev', 'FOUNDATION line live')), tool('s2', 11), said('s3', 12, Q('Line is live; no news for you.')),
    user('f1', 20, `[fwd from gm] ${mail('peer-dev', 'build report')}`), said('f2', 21, Q('Report filed.')),
    user('c1', 30, CARD), said('c2', 31, Q('Noted the answer.')),
    user('j1', 40, JOB), said('j2', 41, Q('Job finished, nothing new.')),
    user('n1', 50, mail('peer-dev', 'build failed')), said('n2', 51, 'The build failed: 3 tests are red.'),
    user('p3', 60, 'thanks'), said('p4', 61, 'You are welcome.'),
  ], 'gm', 'sid', 500, false, true);
  for (const t of ['Line is live; no news for you.', 'Report filed.', 'Job finished, nothing new.']) {
    assert.equal(foldOf(env.items, t), 'machine', t);
    assert.equal(foldOf(env.render_items, t), 'machine', t);
  }
  assert.equal(foldOf(env.items, 'The build failed: 3 tests are red.'), null, 'news from a seat turn stays drawn');
  assert.equal(foldOf(env.items, 'Noted the answer.'), null, "a card answer is Shaw's input: its turn never folds (gm msg_d8f9cb70)");
  const seatLine = env.items.find((i: any) => i.role === 'user' && String(i.text ?? '').includes('FOUNDATION line live'));
  assert.ok(seatLine && !seatLine.fold, "the seat's mail line itself is kept and never folded");
  assert.ok(!JSON.stringify(env).includes('⤷ quiet'));
});

test("the operator's own words and slash commands never fold, marker or not; a Stop hook after a seat turn continues its fold", async () => {
  const { foldMachineTurns, opensFoldableTurn } = await import('./chat-transcript.js');
  for (const text of ['anything new?', '<command-name>/model</command-name>', '<local-command-stdout>ok</local-command-stdout>',
    'Caveat: The messages below were generated by the user while running local commands.']) {
    assert.equal(opensFoldableTurn({ kind: 'text', role: 'user', text }), false, text);
  }
  assert.equal(opensFoldableTurn({ kind: 'text', role: 'user', text: '', wake: 'promote' }), false);
  const t = (uuid: string, role: string, text: string, extra: Record<string, unknown> = {}) => ({ kind: 'text', role, text, uuid, ...extra });
  const out = foldMachineTurns([
    t('s1', 'user', mail('peer-dev', 'status')), t('a1', 'assistant', 'noted\n⤷ quiet'),
    t('h1', 'user', '', { wake: 'beat', hook: true }), t('a2', 'assistant', 'hook handled\n⤷ quiet'),
    t('s2', 'user', mail('peer-dev', 'status')), t('m1', 'user', 'and the invoice?', { mid_turn: true }), t('a3', 'assistant', 'Invoice sent.\n⤷ quiet'),
    t('p1', 'user', '<command-name>/model</command-name>'), t('a4', 'assistant', 'switched\n⤷ quiet'),
  ]);
  assert.deepEqual(out.filter((i: any) => i.role === 'assistant').map((i: any) => [i.text, i.fold ?? null]), [
    ['noted', 'machine'], ['hook handled', 'machine'], ['Invoice sent.', null], ['switched', null]]);
});

test("mail that carries a person's words never folds: telegram, client feedback, forwarded or not; a hand-typed [fwd from] is his (review r1)", async () => {
  const { opensFoldableTurn } = await import('./chat-transcript.js');
  const line = (text: string) => ({ kind: 'text', role: 'user', text });
  for (const from of ['telegram', 'client-feedback', 'shaw', 'operator', 'web']) {
    assert.equal(opensFoldableTurn(line(mail(from, 'can you check the invoice?'))), false, from);
    assert.equal(opensFoldableTurn(line(`[fwd from gm] ${mail(from, 'forwarded ask')}`)), false, `fwd ${from}`);
  }
  assert.equal(opensFoldableTurn(line('[fwd from x] what I typed myself')), false);
  assert.equal(opensFoldableTurn(line(mail('peer-dev', 'report'))), true);
  const env = normalizeTranscript([
    user('p1', 0, 'start'), said('p2', 1, 'Started.'),
    user('t1', 10, mail('telegram', 'is the site up?')), said('t2', 11, Q('Yes, it is up.')),
    user('c1', 20, mail('client-feedback', 'the button is broken')), said('c2', 21, Q('Logged the button report.')),
  ], 'gm', 'sid', 500, false, true);
  assert.equal(foldOf(env.items, 'Yes, it is up.'), null);
  assert.equal(foldOf(env.items, 'Logged the button report.'), null);
});

test("a seat's mail queued mid-turn continues the turn it landed in: never folds a person's turn, keeps a quiet turn's fold (review r1)", async () => {
  const { foldMachineTurns } = await import('./chat-transcript.js');
  const t = (uuid: string, role: string, text: string, extra: Record<string, unknown> = {}) => ({ kind: 'text', role, text, uuid, ...extra });
  const out = foldMachineTurns([
    t('p1', 'user', 'fix the build'), t('a1', 'assistant', 'Working on it.'),
    t('q1', 'user', mail('peer-dev', 'status'), { queued: true }), t('a2', 'assistant', 'Build fixed.\n⤷ quiet'),
    t('s1', 'user', mail('peer-dev', 'report')), t('a3', 'assistant', 'noted'),
    t('q2', 'user', mail('peer-dev', 'another report'), { queued: true }), t('a4', 'assistant', 'both noted\n⤷ quiet'),
    t('q3', 'user', 'and the invoice?', { queued: true }), t('a5', 'assistant', 'Invoice sent.\n⤷ quiet'),
  ]);
  assert.deepEqual(out.filter((i: any) => i.role === 'assistant').map((i: any) => [i.text, i.fold ?? null]), [
    ['Working on it.', null], ['Build fixed.', null], ['noted', 'machine'], ['both noted', 'machine'], ['Invoice sent.', null]]);
});

test("a card, questionnaire, approval or human-task answer is Shaw's input: its turn never folds, marker or not (gm msg_d8f9cb70)", async () => {
  const { opensFoldableTurn } = await import('./chat-transcript.js');
  for (const text of ['[DECISION ANSWERED apr_1 by shaw] Merge it? -> Yes', '[MULTI-PART DECISION ANSWERED apr_2] a, b',
    '[APPROVAL RESOLVED apr_3] approved', '[HUMAN-TASK done] plugged in the phone', '[questionnaire-answers q1] ...',
    '[questionnaire-discarded q2]']) {
    assert.equal(opensFoldableTurn({ kind: 'text', role: 'user', text }), false, text);
  }
});

test("his card answer delivered as approval-loop mail, and a relay of his words, never fold; Arturo's telemetry, a lapsed card and a relay's reply to a seat do (gm msg_9333d2c2, #902)", () => {
  const env = normalizeTranscript([
    user('p1', 0, 'start'), said('p2', 1, 'Started.'),
    user('a1', 10, mail('approval-loop', 'Approval apr_1 resolved')), said('a2', 11, Q('Merged as you chose.')),
    user('a3', 20, mail('approval-loop', 'Approval apr_2 resolved (fallback)')), said('a4', 21, Q('Done per your answer.')),
    user('v1', 30, mail('arturo', '[voice thread gm-chat call native-1] is the site up?')), said('v2', 31, Q('Yes, it is up.')),
    user('v3', 40, mail('arturo', 'Investigate the nightly export')), said('v4', 41, Q('On it.')),
    user('g1', 50, mail('chatgpt', 'Refresh the ground truth doc', 'msg_fm_gpt')), said('g2', 51, Q('Refreshed.')),
    user('g3', 60, mail('grok-bot', 'Shaw order: add an illustration', 'msg_fm_grok')), said('g4', 61, Q('Added.')),
    user('g7', 65, mail('chatgpt', 're: Refresh the ground truth doc', 'msg_fm_gpt_reply')), said('g8', 66, Q('Closed the thread.')),
    user('g5', 70, mail('inspiration-app', 'Weekly digest 12-11')), said('g6', 71, Q('Read it.')),
    user('m1', 80, mail('arturo', 'ARTURO MISS native-2: Hey, A')), said('m2', 81, Q('Miss noted.')),
    user('m3', 90, mail('approval-loop', 'Approval apr_3 discarded')), said('m4', 91, Q('Card lapsed, moving on.')),
    user('p3', 100, 'thanks'), said('p4', 101, 'Welcome.'),
  ], 'gm', 'sid', 500, false, true);
  for (const t of ['Merged as you chose.', 'Done per your answer.', 'Yes, it is up.', 'On it.', 'Refreshed.', 'Added.', 'Read it.']) {
    assert.equal(foldOf(env.items, t), null, t);
  }
  for (const t of ['Miss noted.', 'Card lapsed, moving on.', 'Closed the thread.']) assert.equal(foldOf(env.items, t), 'machine', t);
  assert.ok(!JSON.stringify(env).includes('personWords'), 'the flag never reaches a client');
});

test('mailCarriesPersonWords: person surfaces, relays, card answers; seats, daemons and telemetry are not', async () => {
  const { mailCarriesPersonWords } = await import('../lib/audience.js');
  for (const [from, subject, want] of [
    ['telegram', 'is the site up?', true], ['arturo', '[voice call native-1] Shaw asks', true],
    ['arturo', '[unverified caller] Investigate', true], ['chatgpt', 'Draft messaging notes', false],
    ['approval-loop', 'Approval apr_9 resolved', true], ['arturo', 'ARTURO MISS native-1: x', false],
    ['arturo', 'ARTURO TEXT CANARY FAIL: a text turn', false], ['approval-loop', 'Approval apr_9 expired', false],
    ['peer-dev', 'build report', false], ['disk-guard', '[disk-guard] root 93% used', false],
  ] as const) {
    assert.equal(mailCarriesPersonWords(mail(from, subject)), want, `${from}: ${subject}`);
    assert.equal(mailCarriesPersonWords(`[fwd from gm] ${mail(from, subject)}`), want, `fwd ${from}: ${subject}`);
  }
  assert.equal(mailCarriesPersonWords('just words'), false);
  const { readRelayMessage } = await import('../services/queued-merge.js');
  assert.equal(mailCarriesPersonWords(mail('chatgpt', 'Draft messaging notes', 'msg_fm_gpt'), readRelayMessage), true, 'an unsolicited ChatGPT relay');
  assert.equal(mailCarriesPersonWords(mail('chatgpt', 're: x', 'msg_fm_gpt_reply'), readRelayMessage), false, 'a ChatGPT reply to a seat');
});

/** A line typed into the pane while the agent worked: the harness logs it as a queued_command attachment. */
const queuedLine = (uuid: string, s: number, text: string) => JSON.stringify({
  type: 'attachment', uuid, timestamp: T(s), attachment: { type: 'queued_command', prompt: text, origin: { kind: 'human' } } });

test("his relayed words or mailed card answer queued mid-turn open their own turn, which never folds (review r1 on #900)", () => {
  const env = normalizeTranscript([
    user('p1', 0, 'start'), said('p2', 1, 'Started.'),
    user('d1', 10, mail('disk-guard', '[disk-guard] root 93% used')), said('d2', 11, 'Looking at the disk.'),
    queuedLine('q12', 12, mail('arturo', '[voice call native-1] is the site up?')),
    said('d3', 14, Q('Yes, the site is up.')),
    user('d4', 20, mail('disk-guard', '[disk-guard] root 94% used')), said('d5', 21, 'Checking.'),
    queuedLine('q22', 22, mail('approval-loop', 'Approval apr_1 resolved')),
    said('d6', 24, Q('Merged as you chose.')),
  ], 'gm', 'sid', 500, false, true);
  assert.equal(foldOf(env.items, 'Yes, the site is up.'), null);
  assert.equal(foldOf(env.items, 'Merged as you chose.'), null);
});

// gm msg_9ef8c753 (12-31, ios-watch-dev's measurement on gm's live route): a seat's mail typed into gm's pane while gm
// answered Shaw (logged as a queued_command) opened a machine turn of its own in tagAudience, so gm's reply to Shaw was
// tagged audience=agent and iOS drew a later empty quiet reply as the turn's answer. Same shape, neutral words.
test("a seat's mail queued mid-turn keeps the operator's reply in his turn: audience user, his exchange", () => {
  const env = normalizeTranscript([
    user('p1', 0, 'can I ask any agent about any card?'), tool('p2', 2),
    queuedLine('q3', 4, mail('peer-dev', 're: chip order superseded')), tool('p4', 6), tool('p5', 8),
    said('p6', 10, 'Yes, and I have added that.'),
    user('m1', 20, mail('peer-dev', 're: chip addendum')), tool('m2', 21), said('m3', 22, Q('')),
  ], 'gm', 'sid', 500, false, true);
  const reply = env.items.find((i: any) => i.kind === 'text' && i.role === 'assistant' && i.text === 'Yes, and I have added that.');
  assert.ok(reply, 'the reply is in the log');
  assert.equal(reply.audience, 'user', 'his reply is drawn, not folded into the strip');
  assert.equal(reply.exchange, 'p1', 'it answers his message');
  assert.equal(reply.fold ?? null, null);
  const queued = env.items.find((i: any) => i.kind === 'text' && i.role === 'user' && /chip order superseded/.test(String(i.text)));
  assert.ok(queued, 'the mail line is in the log');
  assert.equal(queued.exchange, 'p1', "the mail line sits in his turn's strip");
  assert.equal(queued.continues_turn, true, 'stamped, so readers that count turns after settling split here too');
  const later = env.items.find((i: any) => i.kind === 'text' && i.role === 'user' && /chip addendum/.test(String(i.text)));
  assert.equal(later.continues_turn, undefined, 'mail at an idle prompt still opens its own turn');
  const rendered = env.render_items.find((i: any) => i.text === 'Yes, and I have added that.');
  assert.ok(rendered && rendered.audience === 'user', 'render_items agree');
});

test("his words queued mid-turn still open his own turn (control for the rule above)", () => {
  const env = normalizeTranscript([
    user('p1', 0, 'first ask'), tool('p2', 2),
    queuedLine('q3', 4, 'and a second thing'), tool('p4', 6), said('p5', 8, 'Both done.'),
  ], 'gm', 'sid', 500, false, true);
  const reply = env.items.find((i: any) => i.kind === 'text' && i.role === 'assistant' && i.text === 'Both done.');
  assert.equal(reply.audience, 'user');
  assert.equal(reply.exchange, 'q3', 'the reply answers his newest message');
});

test('every queued wake continues his turn, rotation too: his answer after it stays his (review r2 on #1004)', () => {
  const PROMOTE = "[MSG from identity-store | critical] (sent 0m ago) [PROMOTE] you are canonical — Read /tmp/agent-msg-msg_p1.md and act on it.";
  for (const wake of ['bg-beat -> gm: rotation ready', PROMOTE, 'ingest your hydrate digest, then hold',
    '[LINEAGE RESUME] pick up where the last session left off']) {
    const env = normalizeTranscript([
      user('p1', 0, 'how is the build?'), tool('p2', 1),
      queuedLine('q3', 2, wake), tool('p4', 3), said('p5', 4, 'The build is green.'),
    ], 'gm', 'sid', 500, false, true);
    const reply = env.items.find((i: any) => i.kind === 'text' && i.role === 'assistant' && i.text === 'The build is green.');
    assert.ok(reply, wake);
    assert.equal(reply.audience, 'user', `his answer after a queued "${wake.slice(0, 20)}" is drawn as his`);
    assert.equal(reply.exchange, 'p1', wake);
    assert.equal(reply.fold ?? null, null, wake);
  }
});

test('a queued beat at the very start of a log opens nothing: no exchange, his first message opens the first turn', () => {
  // Review r2 on #1004: the stamp ran after the leading strip, so a typed beat (openerKind 'person') at a log's or a
  // chunk's head opened a turn and took its own uuid as the exchange.
  const env = normalizeTranscript([
    queuedLine('q0', 0, 'bg-beat -> gm: re: hello'), tool('t1', 1), said('t2', 2, Q('Noted.')),
    user('p1', 10, 'hi'), said('p2', 11, 'Hello.'),
  ], 'gm', 'sid', 500, false, true);
  const q0 = env.items.find((i: any) => i.uuid === 'q0');
  assert.ok(q0, 'the beat line is in the log (emptied)');
  assert.equal(q0.continues_turn, true);
  assert.equal(q0.exchange, undefined, 'it took no exchange of its own');
  const noted = env.items.find((i: any) => i.kind === 'text' && i.role === 'assistant' && i.text === 'Noted.');
  assert.ok(noted);
  assert.equal(noted.audience, 'agent', 'before any turn: the strip');
  const hello = env.items.find((i: any) => i.kind === 'text' && i.role === 'assistant' && i.text === 'Hello.');
  assert.equal(hello.audience, 'user');
  assert.equal(hello.exchange, 'p1');
});

test('a seat mail queued inside a hidden rotation turn stays hidden with it (review r3 on #1004)', () => {
  // hideWakes ended the drop at any queued line; the line now continues the rotation turn, so its tail came back and
  // every reader but tagAudience counted it in the turn before (his): the away card read the mail's answer as his.
  const env = normalizeTranscript([
    user('p1', 0, 'how is the build?'), said('p2', 1, 'The build is green.'),
    user('l1', 10, '[LINEAGE ASSIST] help the successor with its readback'), tool('l2', 11),
    queuedLine('q3', 12, mail('peer-dev', 're: readback')), tool('l4', 13), said('l5', 14, 'Handled the mail.'),
  ], 'gm', 'sid', 500, false, true);
  const texts = env.items.filter((i: any) => i.kind === 'text').map((i: any) => i.text);
  assert.ok(!texts.includes('Handled the mail.'), 'the hidden turn stays hidden, tail included');
  const green = env.items.find((i: any) => i.kind === 'text' && i.text === 'The build is green.');
  assert.equal(green.audience, 'user');
});

test('render_items carry continues_turn on the user node, so a client splitting them can honour it', () => {
  const env = normalizeTranscript([
    user('p1', 0, 'can I ask any agent about any card?'), tool('p2', 2),
    queuedLine('q3', 4, mail('peer-dev', 're: chip order superseded')), said('p6', 10, 'Yes.'),
  ], 'gm', 'sid', 500, false, true);
  const node = env.render_items.find((n: any) => n.kind === 'user' && /chip order superseded/.test(String(n.text)));
  assert.ok(node, 'the mail line is a render node');
  assert.equal(node.continues_turn, true);
});
