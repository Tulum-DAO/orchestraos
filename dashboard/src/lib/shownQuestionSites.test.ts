// #781 (orchestraos-builder): a long question's card keeps the pane's slice in menu.question_visible and its full text
// in menu.question. The live menu carries the slice, so every dismiss matches on what the pane showed: this pins every
// dismiss site there is (three here; a tree with more has them all checked), and any new one.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';

const SRC = new URL('..', import.meta.url).pathname;
function files(dir: string): string[] {
  return readdirSync(dir).flatMap((f) => {
    const p = join(dir, f);
    if (statSync(p).isDirectory()) return files(p);
    return /\.tsx?$/.test(f) && !/\.test\./.test(f) ? [p] : [];
  });
}

test('every dismissMenuCard call passes the question the pane showed (shownQuestion)', () => {
  const calls: string[] = [];
  for (const f of files(SRC)) {
    const s = readFileSync(f, 'utf8');
    for (const m of s.matchAll(/await dismissMenuCard\(([^;]*?)\)(?: :|;)/g)) calls.push(`${f.slice(SRC.length)}: ${m[1]}`);
  }
  assert.ok(calls.length >= 3, `found ${calls.length} dismiss calls`);
  for (const c of calls) assert.match(c, /shownQuestion\(/, c);
});
