/**
 * A pick's note from the chat card (Shaw 12-17 via ios-watch-dev msg_1e4c5239, gm GO msg_3030e7fb): POST
 * /api/agents/:id/agent-key {key, note, confirm, expect} goes to the gateway's /agent-key as {key, note}, which replays
 * it like a card's note (arrows onto the option, n, the words, Enter, each step verified; a screen it cannot read
 * refuses before typing, 409 with not_sent). One line only, as the gateway's note_is_one_line reads it.
 *
 * Run: npx tsx --test src/routes/agents.note.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { noteOf } from './agents.js';

test('no note is none (a plain pick)', () => {
  assert.equal(noteOf(undefined), null);
  assert.equal(noteOf(null), null);
});

test('a note passes through exactly as typed', () => {
  for (const ok of ['Keep the logs short', '  spaces kept  ', 'émoji 👍🏽 and "quotes" and it\'s fine', 'x'.repeat(2000)]) {
    assert.equal(noteOf(ok), ok);
  }
});

test('a note the notes field cannot take is refused before the gateway', () => {
  for (const bad of [7, {}, '', '   ', 'two\nlines', 'cr\rhere', 'tab\there', 'a\u0000b', 'del\u007f', 'c1\u0085',
                     'ls x', 'ps x', 'lone\ud800surrogate', 'x'.repeat(2001)]) {
    assert.equal(noteOf(bad), 'bad', JSON.stringify(bad).slice(0, 40));
  }
});

test('the route forwards the note with its key and never with write_in or dismiss', async () => {
  const { readFileSync } = await import('node:fs');
  const src = readFileSync(new URL('./agents.ts', import.meta.url), 'utf8');
  assert.match(src, /\.\.\.\(note \? \{ note \} : \{\}\)/);
  assert.match(src, /a note goes with a key, not with write_in or dismiss/);
  assert.match(src, /AbortSignal\.timeout\(note \? 25000 : 10000\)/);
});
