/**
 * getAllAgentStates keeps each state file's parse while the file is unchanged: the agent list read and parsed 2,000+
 * json files on every request, seconds of event loop under load (2026-12-01). Review round 1 (#764): cached data must
 * survive a caller's nested write, and a same-size rewrite inside one timestamp tick must still be seen.
 * Run: npx tsx --test src/services/state-reader.cache.test.ts   (from api/)
 */
import { test, mock } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'fs';
import path from 'path';
import { testTmpDir } from '../lib/testTmp.js';

const dir = testTmpDir('state-cache-');
process.env.ORCHESTRA_DIR = dir;
fs.mkdirSync(path.join(dir, 'state', 'agents'), { recursive: true });
const put = (rel: string, v: unknown, mtimeS?: number) => {
  const p = path.join(dir, 'state', rel);
  fs.writeFileSync(p, JSON.stringify(v));
  if (mtimeS) fs.utimesSync(p, mtimeS, mtimeS);
};
put('alpha.json', { status: 'idle' }, 1_000);
put('agents/alpha.json', { session_id: 's1' }, 1_000);
put('beta.json', { status: 'working' }, 1_000);
put('gamma.json', { status: 'idle', menu: { options: ['a'] } }, 1_000);

// utimes sets ctime to now, so every file here is "just written": run the clock ahead past the racy window
// unless a test is about that window.
const realNow = Date.now.bind(Date);
const later = () => mock.method(Date, 'now', () => realNow() + 60_000);

const { getAllAgentStates } = await import('./state-reader.js');

test('an unchanged file is parsed once; a changed one again; a removed one is gone', () => {
  const clock = later();
  const reads = mock.method(fs, 'readFileSync');
  try {
    getAllAgentStates();                          // fill the cache with the clock past every racy window
    reads.mock.resetCalls();
    const a = getAllAgentStates();
    assert.deepEqual(a.alpha, { status: 'idle', session_id: 's1' });
    const first = reads.mock.callCount();
    assert.equal(first, 0, 'settled cache: no file read');
    getAllAgentStates();
    assert.equal(reads.mock.callCount(), first, 'nothing changed: no file read again');
    put('beta.json', { status: 'parked', note: 'longer now' }, 2_000);
    assert.deepEqual(getAllAgentStates().beta, { status: 'parked', note: 'longer now' });
    assert.equal(reads.mock.callCount(), first + 1, 'only the changed file');
    fs.unlinkSync(path.join(dir, 'state', 'beta.json'));
    assert.equal(getAllAgentStates().beta, undefined);
  } finally {
    reads.mock.restore();
    clock.mock.restore();
  }
});

test('a caller changing what it got never changes the next answer, top level or nested', () => {
  const clock = later();
  try {
    const a = getAllAgentStates();
    (a.alpha as Record<string, unknown>).status = 'scribbled';
    assert.equal(getAllAgentStates().alpha.status, 'idle');
    const menu = getAllAgentStates().gamma.menu as { options: string[] };
    assert.throws(() => { menu.options.push('b'); }, TypeError, 'nested cached data is frozen');
    assert.throws(() => { (menu as Record<string, unknown>).options = []; }, TypeError);
    assert.deepEqual(getAllAgentStates().gamma.menu, { options: ['a'] });
  } finally {
    clock.mock.restore();
  }
});

test('a same-size rewrite that leaves every stat field equal is still seen when it landed near the read', () => {
  // A filesystem whose clock tick hides the rewrite: stat answers exactly what it answered before.
  const p = path.join(dir, 'state', 'delta.json');
  fs.writeFileSync(p, JSON.stringify({ status: 'idle' }));
  const frozenStat = fs.statSync(p);
  const stat = mock.method(fs, 'statSync', ((f: fs.PathLike, o?: unknown) =>
    String(f) === p ? frozenStat : (fs.statSync as any).mock.original(f, o)) as typeof fs.statSync);
  try {
    assert.equal(getAllAgentStates().delta.status, 'idle');
    fs.writeFileSync(p, JSON.stringify({ status: 'busy' }));   // same size, same (faked) stat
    assert.equal(getAllAgentStates().delta.status, 'busy', 'an entry read inside the racy window is not trusted');
  } finally {
    stat.mock.restore();
    fs.unlinkSync(p);
  }
});
