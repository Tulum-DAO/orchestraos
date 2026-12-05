// While the API restarts, the chat keeps the thread it has (a chat once redrew as
// cards and "Chose:" lines only for ~10 s). Right after a restart the transcript route answers 200 with no items and
// an error ("no transcript resolved"), and the stream can open with an empty snapshot and no session; neither is a read.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { applyStreamEvent, pollItems } from './transcriptStream.ts';

const it = (uuid: string) => ({ kind: 'text', role: 'assistant', text: uuid, uuid }) as never;
const prev = [it('a'), it('b')];
const snap = (items: never[], session_id: string | null) => ({ type: 'snapshot' as const, id: 'x', agent_id: 'b', session_id, grammar_version: 2, items });

test('stream: an empty snapshot keeps the thread; a snapshot that does not meet it replaces it', () => {
  assert.deepEqual(applyStreamEvent(prev, snap([], null)), prev);
  assert.deepEqual(applyStreamEvent(prev, snap([it('c')], 's1')), [it('c')]);
  // An empty snapshot never empties the thread, a session or not (the route spans sessions).
  assert.deepEqual(applyStreamEvent(prev, snap([], 's2')), prev, 'an empty snapshot with a session keeps the thread too');
});

test('poll: an answer with an error and no items keeps the thread; anything else is the thread', () => {
  assert.deepEqual(pollItems(prev, { items: [], error: 'no transcript resolved' }), prev);
  assert.deepEqual(pollItems(prev, { items: [it('c')], error: undefined }), [it('c')]);
  assert.deepEqual(pollItems(prev, { items: [], error: undefined }), []);
  assert.deepEqual(pollItems([], { items: [], error: 'no transcript resolved' }), []);
});

test('the chat uses the poll rule', () => {
  const v = readFileSync(new URL('../components/chat/TranscriptChatView.tsx', import.meta.url), 'utf8');
  assert.match(v, /setItems\(\(prev\) => mergeWindow\(prev, pollItems\(prev, r\)\)\)/);
});
