// Cards created this turn (lib/turnCards.ts) ride on the turn's CLOSING reply. When a later reply lands, the cards
// move to it, after the earlier reply was already sent to streaming clients: deltas only append, so the change on
// a sent item is re-sent as a snapshot, like `fold`. Run: npx tsx --test src/services/transcript-tail.cards.test.ts
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync, appendFileSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import Database from 'better-sqlite3';

const dir = testTmpDir('tail-cards-');
mkdirSync(join(dir, 'state'), { recursive: true });
process.env.ORCHESTRA_DIR = dir;
process.env.HOME = join(dir, 'home');
process.env.MSG_DB_PATH = join(dir, 'no-tasks.db');
process.env.APPROVAL_DB_PATH = join(dir, 'state', 'tasks.db');
if (!process.env.ORCHESTRA_CONFIG) {
  process.env.ORCHESTRA_CONFIG = join(new URL('../../..', import.meta.url).pathname, 'orchestra.example.toml');
}
writeFileSync(join(dir, 'registry.json'), JSON.stringify({ agents: { gm: {} } }));
const T = (s: number) => `2026-12-11T06:00:${String(s).padStart(2, '0')}.000Z`;
const db = new Database(process.env.APPROVAL_DB_PATH);
db.exec('CREATE TABLE approval_requests (id TEXT PRIMARY KEY, from_agent TEXT, created_at TEXT, evidence TEXT)');
db.prepare('INSERT INTO approval_requests VALUES (?,?,?,NULL)').run('apr_1a2b3c4d_11112222', 'gm', T(2));
db.close();
const { TranscriptTailer } = await import('./transcript-tail.js');

const user = (uuid: string, s: number, text: string) =>
  JSON.stringify({ type: 'user', uuid, timestamp: T(s), message: { role: 'user', content: text } }) + '\n';
const said = (uuid: string, s: number, text: string) => JSON.stringify({
  type: 'assistant', uuid, timestamp: T(s), message: { id: `m-${uuid}`, role: 'assistant', content: [{ type: 'text', text }] } }) + '\n';

test('a later reply takes the turn\'s cards: the earlier sent reply is re-sent without them', () => {
  const f = join(dir, 'sid.jsonl');
  writeFileSync(f, user('p1', 0, 'file the card') + said('p2', 3, 'Filed it, running the tests.'));
  const t = new TranscriptTailer({ agentId: 'gm', resolve: () => ({ path: f, sid: 'sid' }) });
  const got: any[] = [];
  t.subscribe((ev: any) => got.push(ev));
  assert.deepEqual(got[0].items.find((i: any) => i.uuid === 'p2')?.cards, ['apr_1a2b3c4d_11112222']);
  appendFileSync(f, said('p3', 9, 'Tests pass.'));
  t.tick();
  const last = got[got.length - 1];
  assert.equal(last.type, 'snapshot', 'the moved cards go out as a snapshot');
  assert.equal(last.items.find((i: any) => i.uuid === 'p2')?.cards, undefined);
  assert.deepEqual(last.items.find((i: any) => i.uuid === 'p3')?.cards, ['apr_1a2b3c4d_11112222']);
});

test('a card decided AFTER the reply was sent arrives live: the unchanged log is re-read and the reply re-sent', async () => {
  const { putDecision } = await import('../lib/cardAttachStore.js');
  const f = join(dir, 'sid2.jsonl');
  writeFileSync(f, user('q1', 20, 'what about the top-up') + said('q2', 25, 'The top-up is waiting on you.'));
  const t = new TranscriptTailer({ agentId: 'gm', resolve: () => ({ path: f, sid: 'sid2' }) });
  const got: any[] = [];
  t.subscribe((ev: any) => got.push(ev));
  assert.equal(got[0].items.find((i: any) => i.uuid === 'q2')?.cards, undefined);
  t.tick();
  assert.equal(got.length, 1, 'nothing changed: nothing sent');
  putDecision(dir, { reply_uuid: 'q2', agent: 'gm', session: 'sid2', reply_ts: T(25), card_id: 'apr_5e5e5e5e_42',
    reason: 'attach', score: 0.9, model: 'fixture', tokens_in: 1, tokens_out: 1, why: null, decided_at: T(26) });
  t.tick();
  const last = got[got.length - 1];
  assert.equal(got.length, 2);
  assert.equal(last.type, 'snapshot');
  assert.deepEqual(last.items.find((i: any) => i.uuid === 'q2')?.cards, ['apr_5e5e5e5e_42']);
  assert.deepEqual(last.render_items.find((n: any) => n.kind === 'assistant')?.cards, ['apr_5e5e5e5e_42']);
});

test('the kill switch reaches an open stream: the chip goes at once, and comes back when lifted (review r2 M-NEW-2)', async () => {
  const { putDecision } = await import('../lib/cardAttachStore.js');
  const f = join(dir, 'sid3.jsonl');
  writeFileSync(f, user('k1', 30, 'what about the top-up') + said('k2', 35, 'The top-up is waiting on you.'));
  putDecision(dir, { reply_uuid: 'k2', agent: 'gm', session: 'sid3', reply_ts: T(35), card_id: 'apr_6f6f6f6f_43',
    reason: 'attach', score: 0.9, model: 'fixture', tokens_in: 1, tokens_out: 1, why: null, decided_at: T(36) });
  const t = new TranscriptTailer({ agentId: 'gm', resolve: () => ({ path: f, sid: 'sid3' }) });
  const got: any[] = [];
  t.subscribe((ev: any) => got.push(ev));
  assert.deepEqual(got[0].items.find((i: any) => i.uuid === 'k2')?.cards, ['apr_6f6f6f6f_43']);
  const off = join(dir, 'state', 'card-attach.off');
  writeFileSync(off, '');
  try {
    t.tick();
    const last = got[got.length - 1];
    assert.equal(got.length, 2, 'the unchanged log is re-read when the switch flips');
    assert.equal(last.items.find((i: any) => i.uuid === 'k2')?.cards, undefined);
  } finally { rmSync(off, { force: true }); }
  t.tick();
  assert.deepEqual(got[got.length - 1].items.find((i: any) => i.uuid === 'k2')?.cards, ['apr_6f6f6f6f_43']);
});
