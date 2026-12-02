// The ack marker is never drawn: a seat may end a reply with the line "⤷ continuing" (U+2937, a space, "continuing")
// to say it goes on working. The chat drops that last line and the blank line before it; the rest of the reply shows
// as written. Only the LAST line: a mention inside the text stays. A reply that is only the marker shows nothing.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { ACK_MARKER, stripAckMarker } from './ackMarker.ts';
import { buildRenderList, type ChatItem } from './transcript.ts';
import { threadFromTranscript, threadMessages } from './threadKit/thread.ts';
import { liveTextOf } from './transcriptStream.ts';
import type { LiveTextEvent } from './transcript.gen.ts';

const say = (uuid: string, role: 'user' | 'assistant', text: string) =>
  ({ kind: 'text', role, text, uuid, ts: '2026-11-22T17:30:00Z' }) as ChatItem;
const ev = (blocks: { uuid: string | null; text: string }[], done = false): LiveTextEvent => ({
  agent_id: 'avatar-dev', message_id: 'm1', text: blocks.map((b) => b.text).join('\n\n'), blocks, done,
});

test('the marker is U+2937, a space, "continuing"', () => {
  assert.equal(ACK_MARKER, '⤷ continuing');
});

test('a reply ending on the marker: the line and the blank line before it go, the rest stays as written', () => {
  assert.equal(stripAckMarker('Done: r21 is live.\n\n⤷ continuing'), 'Done: r21 is live.');
  assert.equal(stripAckMarker('Done.\n⤷ continuing'), 'Done.', 'no blank line before it');
  assert.equal(stripAckMarker('Done.\n\n⤷ continuing\n'), 'Done.', 'a trailing newline after it');
  assert.equal(stripAckMarker('Done.\r\n\r\n⤷ continuing'), 'Done.', 'CRLF');
  assert.equal(stripAckMarker('**Result**\n\n- one\n- two\n\n⤷ continuing'), '**Result**\n\n- one\n- two', 'Markdown kept whole');
});

test('a reply that is only the marker shows nothing', () => {
  assert.equal(stripAckMarker('⤷ continuing'), '');
  assert.equal(stripAckMarker('\n⤷ continuing\n'), '');
});

test('only the last line, and only exactly the marker: anything else stays', () => {
  for (const t of [
    'I end replies with ⤷ continuing when I go on.',     // a mention inside the text
    '⤷ continuing\n\nThen the real reply.',             // not the last line
    'Done.\n\n⤷ Continuing',                            // not exact
    'Done.\n\n⤷ continuing.',
    'Done.\n\n⤷continuing',
    'Done.\n\n  ⤷ continuing',
    'Done.\n\n> ⤷ continuing',
  ]) assert.equal(stripAckMarker(t), t, JSON.stringify(t));
});

test('the chat (both styles read these nodes) and Copy never hold the marker', () => {
  const items = [say('u1', 'user', 'status?'), say('a1', 'assistant', 'All green.\n\n⤷ continuing')];
  const nodes = buildRenderList(items);
  const reply = nodes.find((n) => n.kind === 'assistant') as { text: string };
  assert.equal(reply.text, 'All green.');
  const [, msg] = threadMessages(threadFromTranscript(items, 'avatar-dev'));
  assert.equal(msg.text, 'All green.');
  assert.equal(msg.copyText, 'All green.');
});

test('a reply that is only the marker draws no row; the operator\'s own words are never touched', () => {
  const nodes = buildRenderList([say('u1', 'user', 'go on\n\n⤷ continuing'), say('a1', 'assistant', '⤷ continuing')]);
  assert.deepEqual(nodes.map((n) => n.kind), ['user']);
  assert.equal((nodes[0] as { text: string }).text, 'go on\n\n⤷ continuing');
});

test('live words: the marker is never drawn, not even while it is being written', () => {
  assert.deepEqual(liveTextOf(ev([{ uuid: null, text: 'All green.\n\n⤷ continuing' }], true), []),
    { text: 'All green.', blocks: [{ uuid: null, text: 'All green.' }], done: true });
  assert.equal(liveTextOf(ev([{ uuid: null, text: '⤷ continuing' }], true), []), null);
  assert.equal(liveTextOf(ev([{ uuid: null, text: 'All green.\n\n⤷ conti' }]), [])?.text, 'All green.', 'a marker half written');
  assert.equal(liveTextOf(ev([{ uuid: null, text: '⤷' }]), []), null);
  // Once the turn is done, a line that only began like the marker is the reply's own.
  assert.equal(liveTextOf(ev([{ uuid: null, text: 'All green.\n\n⤷ conti' }], true), [])?.text, 'All green.\n\n⤷ conti');
});
