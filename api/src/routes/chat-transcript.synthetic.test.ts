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

// The live row's shape (a real session, 2027-01-02 03:35:14Z): 0 tokens, stop_sequence, parent = a dangling tool result.
const filler = JSON.stringify({ type: 'assistant', uuid: 'a-filler', parentUuid: 'r-1', timestamp: '2027-01-02T03:35:14.763Z',
  isApiErrorMessage: false, message: { model: '<synthetic>', role: 'assistant', stop_reason: 'stop_sequence', stop_sequence: '',
    content: [{ type: 'text', text: 'No response requested.' }] } });
const apiError = JSON.stringify({ type: 'assistant', uuid: 'a-err', timestamp: '2027-01-02T03:36:00Z', isApiErrorMessage: true,
  message: { model: '<synthetic>', role: 'assistant', content: [{ type: 'text', text: 'API Error: 529 overloaded' }] } });
const user = (text: string, uuid: string, ts: string) => JSON.stringify({ type: 'user', uuid, timestamp: ts,
  message: { role: 'user', content: text } });
const said = (text: string, uuid: string, ts: string) => JSON.stringify({ type: 'assistant', uuid, timestamp: ts,
  message: { model: 'claude-fable-5-1', role: 'assistant', content: [{ type: 'text', text }] } });

const texts = (lines: string[]) => (normalizeTranscript(lines, 'dev-demo', 's', 150) as any).items
  .filter((i: any) => i.kind === 'text').map((i: any) => `${i.role}:${i.text}`);

test('the resume filler is not drawn: the chat goes from his message straight to the next real reply', () => {
  const got = texts([user('Sample: fix the header', 'u1', '2027-01-02T03:33:28Z'), filler,
    user('Is it ready?', 'u2', '2027-01-02T04:09:41Z'), said('Yes, both fixes are live.', 'a2', '2027-01-02T04:09:47Z')]);
  assert.deepEqual(got, ['user:Sample: fix the header', 'user:Is it ready?', 'assistant:Yes, both fixes are live.']);
});

test('an API-error row stays: the harness is telling him something real', () => {
  const got = texts([user('Sample', 'u1', '2027-01-02T03:35:50Z'), apiError]);
  assert.ok(got.includes('assistant:API Error: 529 overloaded'), JSON.stringify(got));
});

test('the rule: assistant, model <synthetic>, not an API error', () => {
  assert.equal(isSyntheticFiller(JSON.parse(filler)), true);
  assert.equal(isSyntheticFiller(JSON.parse(apiError)), false);
  assert.equal(isSyntheticFiller(JSON.parse(said('real', 'a', 't'))), false);
  assert.equal(isSyntheticFiller({ type: 'user', message: { model: '<synthetic>' } }), false);
  assert.equal(isSyntheticFiller(null), false);
});
