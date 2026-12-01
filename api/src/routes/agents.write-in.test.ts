/**
 * Own words on a live menu, typed at once (Shaw 11-30, gm msg_ddb8aac5): POST /api/agents/:id/agent-key
 * {write_in: {n, text}, confirm, expect} goes to the gateway's /agent-key as {key: n, text}, which picks the write-in
 * option, types the words and presses Enter (its verified three-phase). The words ride their OWN field, never `key` +
 * `text`: an API without this change answers 400 "key required" and sends nothing, where `key` + `text` would have
 * pressed the write-in digit alone and stranded an open text field in the pane.
 *
 * Run: npx tsx --test src/routes/agents.write-in.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { writeInOf } from './agents.js';

test('no write_in is none (a plain pick or a dismiss)', () => {
  assert.equal(writeInOf(undefined), null);
  assert.equal(writeInOf(null), null);
});

test('a write-in passes through: the option number and the words exactly as typed', () => {
  assert.deepEqual(writeInOf({ n: '4', text: 'Neither: ship it Monday' }), { n: '4', text: 'Neither: ship it Monday' });
  assert.deepEqual(writeInOf({ n: 3, text: '  two spaces kept  ' }), { n: '3', text: '  two spaces kept  ' });
  assert.deepEqual(writeInOf({ n: '9', text: 'x'.repeat(2000) }), { n: '9', text: 'x'.repeat(2000) });
});

test('a malformed write-in is refused, never sent as a bare digit', () => {
  for (const bad of ['x', 4, { text: 'words' }, { n: '4' }, { n: '4', text: '' }, { n: '4', text: '   ' },
                     { n: '4', text: 7 }, { n: 'a', text: 'w' }, { n: '0', text: 'w' }, { n: '10', text: 'w' },
                     { n: '4', text: 'x'.repeat(2001) },
                     // blank as the gateway's Python strip reads it (review r64 MAJOR): never the digit alone
                     { n: '4', text: '\u0085' }, { n: '4', text: ' \u001c\u001d\u001e\u001f ' }, { n: '4', text: '\u2028\u00a0' },
                     // the gateway cannot type these: it would fail after pressing the digit (review r64 delta NIT)
                     { n: '4', text: 'a\u0000b' }, { n: '4', text: 'a\ud800b' }]) {
    assert.equal(writeInOf(bad), 'bad', JSON.stringify(bad).slice(0, 60));
  }
});

test('the route forwards the words to the gateway and never a key alone', async () => {
  const { readFileSync } = await import('node:fs');
  const src = readFileSync(new URL('./agents.ts', import.meta.url), 'utf8');
  // the gateway call carries `text` when there is one
  assert.match(src, /\.\.\.\(text \? \{ text \} : \{\}\)/);
  // a body with both `key` and `write_in` is refused (one or the other)
  assert.match(src, /key and write_in are exclusive/);
});
