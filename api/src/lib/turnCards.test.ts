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
db.exec('CREATE TABLE approval_requests (id TEXT PRIMARY KEY, from_agent TEXT, question TEXT, status TEXT, created_at TEXT)');
db.exec('CREATE TABLE questionnaires (id TEXT PRIMARY KEY, from_agent TEXT, title TEXT, status TEXT, created_at TEXT)');
const add = (table: string, id: string, from: string, at: string) =>
  db.prepare(`INSERT INTO ${table} VALUES (?, ?, 'q', 'pending', ?)`).run(id, from, at);
add('approval_requests', 'apr_00000001_1', 'gm', '2026-12-31T09:00:00.123456+00:00');       // before turn 1
add('approval_requests', 'apr_00000002_2', 'gm-g57', '2026-12-31T10:00:05.500000+00:00');   // turn 1, own generation
add('approval_requests', 'apr_00000003_3', 'pm-other', '2026-12-31T10:00:06+00:00');        // turn 1, another seat
add('questionnaires', 'qnr_00000004_4', 'gm', '2026-12-31T10:00:07+00:00');                 // turn 1, questionnaire
add('approval_requests', 'apr_00000005_5', 'gm', '2026-12-31T11:00:05+00:00');              // turn 2
db.close();
process.env.ORCHESTRA_DIR = DATA;

const { stampCards, defaultCardsFor, MAX_TURN_CARDS } = await import('./turnCards.js');
const { normalizeTranscript } = await import('../routes/chat-transcript.js');

const user = (ts: string, extra: any = {}) => ({ kind: 'text', role: 'user', text: 'go', ts, ...extra });
const reply = (ts: string, text = 'done') => ({ kind: 'text', role: 'assistant', text, ts });

test('the live reader: the seat\'s own cards and questionnaires inside the range, oldest first', () => {
  const f = defaultCardsFor(DATA);
  const from = Date.parse('2026-12-31T10:00:00Z'), to = Date.parse('2026-12-31T11:00:00Z');
  assert.deepEqual(f('gm', from, to), ['apr_00000002_2', 'qnr_00000004_4']);
  assert.deepEqual(f('pm-other', from, to), ['apr_00000003_3']);
  assert.deepEqual(defaultCardsFor(join(DATA, 'nowhere'))('gm', from, to), []);   // no store: nothing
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
  const out = stampCards(items, 'gm', () => many);
  assert.deepEqual(out[1].cards, many.slice(1, 1 + MAX_TURN_CARDS));
});

test('mid-turn and queued user lines do not open a turn; a reader that throws leaves the items', () => {
  const items = [user('2026-12-31T10:00:00Z'), user('2026-12-31T10:00:04Z', { mid_turn: true }),
    reply('2026-12-31T10:00:09Z')];
  assert.deepEqual(stampCards(items, 'gm', defaultCardsFor(DATA))[2].cards, ['apr_00000002_2', 'qnr_00000004_4']);
  assert.deepEqual(stampCards(items, 'gm', () => { throw new Error('x'); }), items);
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
