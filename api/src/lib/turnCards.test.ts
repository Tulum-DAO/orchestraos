/**
 * Cards created this turn: a card the seat posted during a turn rides on that turn's closing reply as `cards`
 * (render node too), only that turn's, never another seat's, never an id the text already names.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import Database from 'better-sqlite3';
import { testTmpDir } from './testTmp.js';

const DATA = testTmpDir('turncards-data-');
mkdirSync(join(DATA, 'state', 'agents'), { recursive: true });
const db = new Database(join(DATA, 'state', 'tasks.db'));
db.exec('CREATE TABLE approval_requests (id TEXT PRIMARY KEY, from_agent TEXT, question TEXT, status TEXT, created_at TEXT, evidence TEXT)');
db.exec('CREATE TABLE questionnaires (id TEXT PRIMARY KEY, from_agent TEXT, title TEXT, status TEXT, created_at TEXT)');
const add = (table: string, id: string, from: string, at: string, evidence: string | null = null) =>
  table === 'approval_requests'
    ? db.prepare(`INSERT INTO ${table} VALUES (?, ?, 'q', 'pending', ?, ?)`).run(id, from, at, evidence)
    : db.prepare(`INSERT INTO ${table} VALUES (?, ?, 'q', 'pending', ?)`).run(id, from, at);
add('approval_requests', 'apr_00000001_1', 'gm', '2026-12-31T09:00:00.123456+00:00');       // before turn 1
add('approval_requests', 'apr_00000002_2', 'gm-g57', '2026-12-31T10:00:05.500000+00:00');   // turn 1, own generation
add('approval_requests', 'apr_00000003_3', 'pm-other', '2026-12-31T10:00:06+00:00');        // turn 1, another seat
add('questionnaires', 'qnr_00000004_4', 'gm', '2026-12-31T10:00:07+00:00');                 // turn 1, questionnaire
add('approval_requests', 'apr_00000005_5', 'gm', '2026-12-31T11:00:05+00:00');              // turn 2
add('approval_requests', 'apr_00000006_6', 'gm', '2026-12-31T11:00:06+00:00',                // a REPUSHED backlog card
  JSON.stringify({ repush: { seq: 1, at: '2026-12-31T11:00:06Z', first_created_at: '2026-12-01T08:00:00+00:00' } }));
db.close();
process.env.ORCHESTRA_DIR = DATA;

const { stampCards, defaultCardsFor, MAX_TURN_CARDS } = await import('./turnCards.js');
const { normalizeTranscript } = await import('../routes/chat-transcript.js');

const user = (ts: string, extra: any = {}) => ({ kind: 'text', role: 'user', text: 'go', ts, ...extra });
const reply = (ts: string, text = 'done') => ({ kind: 'text', role: 'assistant', text, ts });

test('the live reader: the seat\'s own cards and questionnaires inside the range, oldest first', () => {
  const f = defaultCardsFor(DATA);
  const from = Date.parse('2026-12-31T10:00:00Z'), to = Date.parse('2026-12-31T11:00:00Z');
  const ids = (rows: { id: string; ms: number }[]) => rows.sort((a, b) => a.ms - b.ms).map((r) => r.id);
  assert.deepEqual(ids(f('gm', from, to)), ['apr_00000002_2', 'qnr_00000004_4']);
  assert.deepEqual(ids(f('pm-other', from, to)), ['apr_00000003_3']);
  assert.deepEqual(defaultCardsFor(join(DATA, 'nowhere'))('gm', from, to), []);   // no store: nothing
  // a repushed card counts at its FIRST time, so it never shows as created in the turn it was repushed in
  assert.deepEqual(ids(f('gm', Date.parse('2026-12-31T11:00:00Z'), Date.parse('2026-12-31T12:00:00Z'))), ['apr_00000005_5']);
});

test('each turn\'s closing reply carries only that turn\'s cards', () => {
  const items = [
    user('2026-12-31T10:00:00Z'), reply('2026-12-31T10:00:03Z', 'working'), reply('2026-12-31T10:00:09Z'),
    user('2026-12-31T11:00:00Z'), reply('2026-12-31T11:00:09Z'),
  ];
  const out = stampCards(items, 'gm', defaultCardsFor(DATA));
  assert.equal(out[1].cards, undefined);                                  // not the turn's closing reply
  assert.deepEqual(out[2].cards, ['apr_00000002_2', 'qnr_00000004_4']);   // never apr_00000001_1 (before) or pm-other's
  assert.deepEqual(out[4].cards, ['apr_00000005_5']);
  assert.equal(items[2].cards, undefined);                                // input untouched
});

test('an id the reply already names is left out; at most MAX_TURN_CARDS', () => {
  const many = Array.from({ length: 8 }, (_, i) => `apr_0000000${i}_9${i}`);
  const items = [user('2026-12-31T10:00:00Z'), reply('2026-12-31T10:00:09Z', `see ${many[0]}`)];
  const at = Date.parse('2026-12-31T10:00:01Z');
  const out = stampCards(items, 'gm', () => many.map((id, i) => ({ id, ms: at + i })));
  assert.deepEqual(out[1].cards, many.slice(1, 1 + MAX_TURN_CARDS));
});

test('mid-turn, queued and system user lines do not open a turn; a reader that throws leaves the items', () => {
  // a card lands BETWEEN the opener and each of those lines: if one opened a turn, the card would be lost
  const fake = () => [{ id: 'apr_0000000a_1', ms: Date.parse('2026-12-31T10:00:02Z') }];
  for (const extra of [{ mid_turn: true }, { queued: true }, { is_system: true }, { continues_turn: true }]) {
    const items = [user('2026-12-31T10:00:00Z'), user('2026-12-31T10:00:04Z', extra), reply('2026-12-31T10:00:09Z')];
    assert.deepEqual(stampCards(items, 'gm', fake)[2].cards, ['apr_0000000a_1'], JSON.stringify(extra));
  }
  const items = [user('2026-12-31T10:00:00Z'), reply('2026-12-31T10:00:09Z')];
  assert.deepEqual(stampCards(items, 'gm', () => { throw new Error('x'); }), items);
});

test('one store read per window, whatever the number of turns', () => {
  let calls = 0;
  const items = Array.from({ length: 30 }, (_, i) => [user(`2026-12-31T1${String(i % 10)}:${10 + i}:00Z`),
    reply(`2026-12-31T1${String(i % 10)}:${10 + i}:09Z`)]).flat();
  stampCards(items, 'gm', () => { calls++; return []; });
  assert.equal(calls, 1);
});

test('the store path follows APPROVAL_DB_PATH and a store created later is read', () => {
  const alt = join(DATA, 'alt.db');
  const was = process.env.APPROVAL_DB_PATH;
  process.env.APPROVAL_DB_PATH = alt;
  try {
    const f = defaultCardsFor(DATA);
    const from = Date.parse('2026-12-31T10:00:00Z'), to = Date.parse('2026-12-31T11:00:00Z');
    assert.deepEqual(f('gm', from, to), []);                            // not there yet
    const d = new Database(alt);
    d.exec('CREATE TABLE approval_requests (id TEXT PRIMARY KEY, from_agent TEXT, created_at TEXT, evidence TEXT)');
    d.prepare('INSERT INTO approval_requests VALUES (?,?,?,NULL)').run('apr_0000000b_2', 'gm', '2026-12-31T10:30:00+00:00');
    d.close();
    assert.deepEqual(f('gm', from, to).map((r) => r.id), ['apr_0000000b_2']);   // read now, no restart
  } finally {
    if (was === undefined) delete process.env.APPROVAL_DB_PATH; else process.env.APPROVAL_DB_PATH = was;
  }
});

test('the transcript route stamps it on the item and the render node', () => {
  const line = (role: 'user' | 'assistant', text: string, ts: string) =>
    JSON.stringify({ type: role, uuid: `u-${ts}`, timestamp: ts, message: { role, content: role === 'user' ? text : [{ type: 'text', text }] } });
  const { items, render_items } = normalizeTranscript(
    [line('user', 'file the card', '2026-12-31T10:00:00Z'), line('assistant', 'Filed.', '2026-12-31T10:00:09Z')],
    'gm', 's', 150);
  const it = items.find((x: any) => x.kind === 'text' && x.role === 'assistant');
  const node = render_items.find((x: any) => x.kind === 'assistant');
  assert.deepEqual(it.cards, ['apr_00000002_2', 'qnr_00000004_4']);
  assert.deepEqual(node.cards, ['apr_00000002_2', 'qnr_00000004_4']);
});

// ---- card guard v2: the attach store is the second source; a short id names its card ------------------------------

const replyU = (ts: string, uuid: string, text = 'done') => ({ kind: 'text', role: 'assistant', text, ts, uuid });

test('a short id in the reply names that card: no second chip under it', () => {
  const at = Date.parse('2026-12-31T10:00:01Z');
  const items = [user('2026-12-31T10:00:00Z'), reply('2026-12-31T10:00:09Z', 'Filed it as apr_0000000c.')];
  const out = stampCards(items, 'gm', () => [{ id: 'apr_0000000c_77', ms: at }, { id: 'apr_0000000d_78', ms: at + 1 }]);
  assert.deepEqual(out[1].cards, ['apr_0000000d_78']);
});

test('the attach store rides on the closing reply: created first, then the attached one, no id twice, cap 5', () => {
  const at = Date.parse('2026-12-31T10:00:01Z');
  const created = ['apr_000000e1_1', 'apr_000000e2_2'];
  const items = [user('2026-12-31T10:00:00Z'), replyU('2026-12-31T10:00:03Z', 'r-mid', 'working'),
    replyU('2026-12-31T10:00:09Z', 'r-close'), user('2026-12-31T11:00:00Z'), replyU('2026-12-31T11:00:09Z', 'r-2')];
  const store = new Map([['r-mid', 'apr_000000f1_9'], ['r-2', 'apr_000000e1_1']]);
  let asked: string[] = [];
  const out = stampCards(items, 'gm', () => created.map((id, i) => ({ id, ms: at + i })),
    (uuids) => { asked = uuids; return new Map([...store].filter(([u]) => uuids.includes(u))); });
  assert.deepEqual(asked.sort(), ['r-2', 'r-close', 'r-mid']);                  // every reply of every turn, one read
  assert.equal(out[1].cards, undefined);                                        // decided on a mid reply: moves to the closing one
  assert.deepEqual(out[2].cards, [...created, 'apr_000000f1_9']);
  assert.deepEqual(out[4].cards, ['apr_000000e1_1']);                           // turn 2: the attached card alone
  // the cap covers both sources; an attached card already created is not drawn twice
  const five = Array.from({ length: 5 }, (_, i) => `apr_000000a${i}_${i}`);
  const capped = stampCards([user('2026-12-31T10:00:00Z'), replyU('2026-12-31T10:00:09Z', 'x')], 'gm',
    () => five.map((id, i) => ({ id, ms: at + i })), () => new Map([['x', 'apr_000000ff_5']]));
  assert.deepEqual(capped[1].cards, five);
  const dup = stampCards([user('2026-12-31T10:00:00Z'), replyU('2026-12-31T10:00:09Z', 'x')], 'gm',
    () => [{ id: five[0], ms: at }], () => new Map([['x', five[0]]]));
  assert.deepEqual(dup[1].cards, [five[0]]);
  // the text names the attached card (full or short): left out
  const named = stampCards([user('2026-12-31T10:00:00Z'), replyU('2026-12-31T10:00:09Z', 'x', 'see apr_000000ff')], 'gm',
    () => [], () => new Map([['x', 'apr_000000ff_5']]));
  assert.equal(named[1].cards, undefined);
  // an attach reader that throws leaves the created cards
  const thrown = stampCards([user('2026-12-31T10:00:00Z'), replyU('2026-12-31T10:00:09Z', 'x')], 'gm',
    () => [{ id: five[0], ms: at }], () => { throw new Error('x'); });
  assert.deepEqual(thrown[1].cards, [five[0]]);
});
