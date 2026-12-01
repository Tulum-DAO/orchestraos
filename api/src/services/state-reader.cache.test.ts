/**
 * getAllAgentStates keeps each state file's parse while its mtime and size are unchanged: the agent list read and
 * parsed 2,000+ json files on every request, seconds of event loop under load (2026-12-01).
 * Run: npx tsx --test src/services/state-reader.cache.test.ts   (from api/)
 */
import { test, mock } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'fs';
import os from 'os';
import path from 'path';

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'state-cache-'));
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

const { getAllAgentStates } = await import('./state-reader.js');

test('an unchanged file is parsed once; a changed one again; a removed one is gone', () => {
  const reads = mock.method(fs, 'readFileSync');
  try {
    const a = getAllAgentStates();
    assert.deepEqual(a.alpha, { status: 'idle', session_id: 's1' });
    const first = reads.mock.callCount();
    getAllAgentStates();
    assert.equal(reads.mock.callCount(), first, 'nothing changed: no file read again');
    put('beta.json', { status: 'parked', note: 'longer now' }, 2_000);
    assert.deepEqual(getAllAgentStates().beta, { status: 'parked', note: 'longer now' });
    assert.equal(reads.mock.callCount(), first + 1, 'only the changed file');
    fs.unlinkSync(path.join(dir, 'state', 'beta.json'));
    assert.equal(getAllAgentStates().beta, undefined);
  } finally {
    reads.mock.restore();
  }
});

test('a caller changing what it got never changes the next answer', () => {
  const a = getAllAgentStates();
  (a.alpha as Record<string, unknown>).status = 'scribbled';
  assert.equal(getAllAgentStates().alpha.status, 'idle');
});
