/**
 * Claude Code's own filler is never a reply bubble: `claude --resume` of a session whose last turn
 * was cut writes an assistant entry with model "<synthetic>" and the words "No response requested." The chat drew it
 * as the agent's reply. API-error and usage-limit rows (also "<synthetic>", but isApiErrorMessage true) stay visible.
 *
 * Run: npx tsx --test src/routes/chat-transcript.synthetic.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { normalizeTranscript, isSyntheticFiller } from './chat-transcript.js';

// The row's shape as Claude Code writes it: 0 tokens, stop_sequence, parent = a dangling tool result.
const filler = JSON.stringify({ type: 'assistant', uuid: 'a-filler', parentUuid: 'r-1', timestamp: '2027-01-01T10:01:00Z',
  isApiErrorMessage: false, message: { model: '<synthetic>', role: 'assistant', stop_reason: 'stop_sequence', stop_sequence: '',
    content: [{ type: 'text', text: 'No response requested.' }] } });
const apiError = JSON.stringify({ type: 'assistant', uuid: 'a-err', timestamp: '2027-01-01T10:02:00Z', isApiErrorMessage: true,
  message: { model: '<synthetic>', role: 'assistant', content: [{ type: 'text', text: 'API Error: 529 overloaded' }] } });
const user = (text: string, uuid: string, ts: string) => JSON.stringify({ type: 'user', uuid, timestamp: ts,
  message: { role: 'user', content: text } });
const said = (text: string, uuid: string, ts: string) => JSON.stringify({ type: 'assistant', uuid, timestamp: ts,
  message: { model: 'claude-fable-5-1', role: 'assistant', content: [{ type: 'text', text }] } });

const texts = (lines: string[]) => (normalizeTranscript(lines, 'dev-demo', 's', 150) as any).items
  .map((i: any) => `${i.role}:${i.text ?? i.kind}`);

test('the resume filler is not drawn: the chat goes from his message straight to the next real reply', () => {
  const got = texts([user('Sample: fix the header', 'u1', '2027-01-01T10:00:00Z'), filler,
    user('Is it ready?', 'u2', '2027-01-01T10:30:00Z'), said('Yes, both fixes are live.', 'a2', '2027-01-01T10:30:05Z')]);
  assert.deepEqual(got, ['user:Sample: fix the header', 'user:Is it ready?', 'assistant:Yes, both fixes are live.']);
});

test('an API-error row stays: the harness is telling him something real', () => {
  const got = texts([user('Sample', 'u1', '2027-01-01T10:01:30Z'), apiError]);
  assert.ok(got.includes('assistant:API Error: 529 overloaded'), JSON.stringify(got));
});

test('the rule: assistant, model <synthetic>, not an API error', () => {
  assert.equal(isSyntheticFiller(JSON.parse(filler)), true);
  assert.equal(isSyntheticFiller(JSON.parse(apiError)), false);
  assert.equal(isSyntheticFiller(JSON.parse(said('real', 'a', 't'))), false);
  assert.equal(isSyntheticFiller({ type: 'user', message: { model: '<synthetic>' } }), false);
  assert.equal(isSyntheticFiller(null), false);
});

test('an older CLI\'s API error without the flag stays, and a harness row with a tool call is never dropped', () => {
  const old = JSON.parse(apiError); delete old.isApiErrorMessage;
  assert.equal(isSyntheticFiller(old), false);
  const limit = JSON.parse(filler); limit.message.content = [{ type: 'text', text: "You've hit your limit · resets 3pm" }];
  assert.equal(isSyntheticFiller(limit), false);
  const withTool = JSON.parse(filler);
  withTool.message.content = [...withTool.message.content, { type: 'tool_use', id: 't9', name: 'Bash', input: {} }];
  assert.equal(isSyntheticFiller(withTool), false);
});

test('only the filler\'s own words are dropped: string content too; any other words or no content stay', () => {
  const str = JSON.parse(filler); str.message.content = 'No response requested.';
  assert.equal(isSyntheticFiller(str), true, 'string content filler');
  const other = JSON.parse(filler); other.message.content = [{ type: 'text', text: 'Prompt is too long' }];
  assert.equal(isSyntheticFiller(other), false, 'an unlisted harness notice without the flag stays');
  const empty = JSON.parse(filler); empty.message.content = [];
  assert.equal(isSyntheticFiller(empty), false, 'no content: kept (nothing to draw)');
});
