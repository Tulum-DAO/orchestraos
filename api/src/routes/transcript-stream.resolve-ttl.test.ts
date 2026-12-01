/**
 * The stream re-resolves a seat's log at most every RESOLVE_TTL_MS (cachedResolve): one resolve is seconds of
 * synchronous work under load, and it ran every beat of every open seat, so every other request waited (2026-12-01).
 * Run: npx tsx --test src/routes/transcript-stream.resolve-ttl.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';

const { cachedResolve, RESOLVE_TTL_MS } = await import('./transcript-stream.js');

function rig(files: Set<string>) {
  let t = 1_000_000;
  let calls = 0;
  let answer: { path: string | null; sid: string | null } = { path: '/logs/a.jsonl', sid: 'a' };
  const r = cachedResolve(() => { calls++; return answer; }, RESOLVE_TTL_MS, () => t, (p) => files.has(p));
  return { r, tick: (ms: number) => { t += ms; }, calls: () => calls, set: (a: typeof answer) => { answer = a; } };
}

test('beats inside the window reuse the last answer; the next window resolves again', () => {
  const x = rig(new Set(['/logs/a.jsonl']));
  for (let i = 0; i < 12; i++) { x.r(); x.tick(250); }          // 3 s of quarter-second beats
  assert.equal(x.calls(), 1);
  x.tick(RESOLVE_TTL_MS);
  x.set({ path: '/logs/b.jsonl', sid: 'b' });                     // a swap: seen once the window is over
  assert.deepEqual(x.r(), { path: '/logs/b.jsonl', sid: 'b' });
  assert.equal(x.calls(), 2);
});

test('a cached file that is gone is resolved again at once', () => {
  const files = new Set(['/logs/a.jsonl']);
  const x = rig(files);
  x.r();
  files.delete('/logs/a.jsonl');
  x.set({ path: '/logs/b.jsonl', sid: 'b' });
  x.tick(10);
  assert.deepEqual(x.r(), { path: '/logs/b.jsonl', sid: 'b' });
  assert.equal(x.calls(), 2);
});

test('no log yet is cached for the window too (no resolve storm for a seat with nothing to read)', () => {
  const x = rig(new Set());
  x.set({ path: null, sid: null });
  x.r(); x.tick(1000); x.r(); x.tick(1000); x.r();
  assert.equal(x.calls(), 1);
});
