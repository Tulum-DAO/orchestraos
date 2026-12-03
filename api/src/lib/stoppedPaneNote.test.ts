import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createPaneNotes, PANE_NOTE_TTL_MS } from './stoppedPaneNote.js';

const tick = () => new Promise<void>((r) => setImmediate(r));

test('first read says CLI not detected and never waits on the probe', () => {
  let calls = 0;
  const notes = createPaneNotes(() => { calls += 1; return new Promise(() => { /* tmux never answers */ }); });
  const n = notes.note('gm');
  assert.deepEqual(n, { pane_command: null, activity: 'Session up, CLI not detected' });
  assert.equal(calls, 1);
});

test('the next read names what the pane is running', async () => {
  const notes = createPaneNotes(async () => 'tmux');
  notes.note('gm');
  await tick();
  const n = notes.note('gm');
  assert.equal(n.pane_command, 'tmux');
  assert.equal(n.activity, 'Session up, but its screen is running tmux, not the agent CLI');
});

test('one probe per session while it is in flight, none while fresh, a new one once stale', async () => {
  let clock = 1_000;
  const seen: string[] = [];
  let release: (v: string | null) => void = () => {};
  const notes = createPaneNotes((s) => { seen.push(s); return new Promise((r) => { release = r; }); }, () => clock);
  notes.note('gm');
  notes.note('gm');
  assert.deepEqual(seen, ['gm']);
  release('bash');
  await tick();
  notes.note('gm');
  assert.deepEqual(seen, ['gm']);
  clock += PANE_NOTE_TTL_MS + 1;
  assert.equal(notes.note('gm').pane_command, 'bash');
  assert.deepEqual(seen, ['gm', 'gm']);
});

test('a failed probe keeps the last answer', async () => {
  let clock = 0;
  let fail = false;
  const notes = createPaneNotes(async () => { if (fail) throw new Error('tmux gone'); return 'node'; }, () => clock);
  notes.note('dev');
  await tick();
  fail = true;
  clock += PANE_NOTE_TTL_MS + 1;
  notes.note('dev');
  await tick();
  assert.equal(notes.note('dev').pane_command, 'node');
});
