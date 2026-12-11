/**
 * The full body behind a "Message from <sender>" line in an agent's chat: read only for the agent it was sent to.
 *
 * Run: npx tsx --test src/routes/agent-messages.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { tmpdir } from 'os';
import { join } from 'path';
import Database from 'better-sqlite3';
import { readAgentMessage } from './agent-messages.js';

function store(): string {
  const p = join(testTmpDir('agent-msg-'), 'tasks.db');
  const db = new Database(p);
  db.exec(`create table messages (id text primary key, from_agent text, to_agent text, subject text, body text,
           priority text, created_at text, type text)`);
  db.prepare('insert into messages values (?,?,?,?,?,?,?,?)').run(
    'msg_demo_1', 'pm-demo', 'dev-demo', 'Sample subject', 'Example body.\n\nSecond paragraph.', 'high', '2026-10-28T12:00:00Z',
    'phase_report');
  db.close();
  return p;
}

test('the agent it was sent to reads the whole body', () => {
  const m = readAgentMessage(store(), 'dev-demo', 'msg_demo_1');
  assert.equal(m?.from_agent, 'pm-demo');
  assert.equal(m?.body, 'Example body.\n\nSecond paragraph.');
  assert.equal(m?.priority, 'high');
  assert.equal(m?.type, 'phase_report', 'the type says whether it is a hand-back');
});

test("a later generation of the same seat reads it too", () => {
  assert.ok(readAgentMessage(store(), 'dev-demo-g2', 'msg_demo_1'));
});

test('another agent cannot read it, and unknown or malformed ids are null', () => {
  const p = store();
  assert.equal(readAgentMessage(p, 'pm-demo', 'msg_demo_1'), null);
  assert.equal(readAgentMessage(p, 'dev-demo', 'msg_missing'), null);
  assert.equal(readAgentMessage(p, 'dev-demo', "x' or '1'='1"), null);
  assert.equal(readAgentMessage(join(tmpdir(), 'no-such-dir', 'tasks.db'), 'dev-demo', 'msg_demo_1'), null);
});

// gm msg_88449ca1 (12-04): a held msg_ chip clears from this route too, so it says whether the mail went out.
test('the message says its status, delivered_at and acked_at (null where the store has none)', () => {
  const p = join(testTmpDir('agent-msg-'), 'tasks.db');
  const db = new Database(p);
  db.exec(`create table messages (id text primary key, from_agent text, to_agent text, subject text, body text,
           priority text, created_at text, type text, status text, delivered_at text, acknowledged_at text)`);
  db.prepare('insert into messages values (?,?,?,?,?,?,?,?,?,?,?)').run('msg_held_1', 'operator', 'pm-demo', null,
    'why not via api?', 'high', '2026-12-04T21:34:45Z', 'held_message', 'acknowledged', '2026-12-04T21:34:48Z',
    '2026-12-04T21:35:01Z');
  db.prepare('insert into messages values (?,?,?,?,?,?,?,?,?,?,?)').run('msg_held_2', 'operator', 'pm-demo', null,
    'still waiting', 'high', '2026-12-04T21:40:00Z', 'held_message', 'pending', null, null);
  db.close();
  const done = readAgentMessage(p, 'pm-demo', 'msg_held_1');
  assert.equal(done?.status, 'acknowledged');
  assert.equal(done?.delivered_at, '2026-12-04T21:34:48Z');
  assert.equal(done?.acked_at, '2026-12-04T21:35:01Z');
  const waiting = readAgentMessage(p, 'pm-demo', 'msg_held_2');
  assert.equal(waiting?.status, 'pending');
  assert.equal(waiting?.delivered_at, null);
  assert.equal(waiting?.acked_at, null);
  const old = readAgentMessage(store(), 'dev-demo', 'msg_demo_1');   // a store without those columns still reads
  assert.equal(old?.body, 'Example body.\n\nSecond paragraph.');
  assert.equal(old?.status, null);
});

// Shaw 2026-12-10 (gm msg_d334479b): no raw JSON body ever reaches a person, whoever sent it. The subject stands in.
test('a JSON body is never served: body null, body_hidden "json"; a body that only looks like JSON is served', () => {
  const p = join(testTmpDir('agent-msg-'), 'tasks.db');
  const db = new Database(p);
  db.exec(`create table messages (id text primary key, from_agent text, to_agent text, subject text, body text,
           priority text, created_at text, type text)`);
  const put = db.prepare('insert into messages values (?,?,?,?,?,?,?,?)');
  put.run('msg_json_1', 'pm-demo', 'dev-demo', '[bg-arm-fleet] armed=1 refused=0',
    '{"disabled": false, "eligible": ["pm-demo"], "armed": ["pm-demo"], "refused": []}', 'low', '2026-12-11T01:15:17Z', 'status');
  put.run('msg_json_2', 'pm-demo', 'dev-demo', 'list', ' [1, 2, 3]\n', 'low', '2026-12-11T01:15:18Z', 'status');
  put.run('msg_text_1', 'pm-demo', 'dev-demo', 'braces', '{not json} but words', 'low', '2026-12-11T01:15:19Z', 'status');
  put.run('msg_text_2', 'pm-demo', 'dev-demo', 'number', '42', 'low', '2026-12-11T01:15:20Z', 'status');
  db.close();
  for (const id of ['msg_json_1', 'msg_json_2']) {
    const m = readAgentMessage(p, 'dev-demo', id);
    assert.equal(m?.body, null, id);
    assert.equal(m?.body_hidden, 'json', id);
    assert.ok(m?.subject, 'the subject still reads');
  }
  assert.equal(readAgentMessage(p, 'dev-demo', 'msg_text_1')?.body, '{not json} but words');
  assert.equal(readAgentMessage(p, 'dev-demo', 'msg_text_2')?.body, '42');
  assert.equal(readAgentMessage(p, 'dev-demo', 'msg_text_1')?.body_hidden, undefined);
});
