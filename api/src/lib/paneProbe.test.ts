/**
 * Lower API CPU (2026-10-15): the transcript route forked tmux + pgrep on every poll.
 * paneProbe answers the same questions from ONE cached tmux call and /proc reads. These pin:
 *  - the same panes as before (first pane's pid for Gemini, active pane's id for the hook file),
 *  - pgrep -P parity (children of every thread), Gemini sid found from child fds,
 *  - the cache: N polls in TTL = 1 tmux call; after TTL or a dead pane = asked again; a miss cached MISS_TTL_MS.
 *
 * Run: npx tsx --test src/lib/paneProbe.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { paneInfo, paneGone, liveGeminiSid, childPids, setPaneProbeDeps, TTL_MS, MISS_TTL_MS, SNAPSHOT_FORMAT, type PaneDeps } from './paneProbe.js';

const CID = 'aaaaaaaa-0000-4000-8000-00000000000a';

/** A fake host: tmux answers `rows`, /proc holds `procs` (pid -> {tasks: tid -> children, fds}). */
function host(rows: string, fixture: Record<string, { tasks: Record<string, string>; fds?: Record<string, string> }>) {
  // A copy: tests kill and add processes, and must never change the fixture a later test reads.
  const procs = structuredClone(fixture);
  const calls = { tmux: 0, children: 0 };
  let t = 1_000_000;
  const d: PaneDeps = {
    tmux: (args) => {
      calls.tmux++;
      assert.deepEqual(args.slice(0, 3), ['list-panes', '-a', '-F']);
      if (rows === 'ERR') throw new Error('no server');
      // `rows` are one session's panes ("pid %id active"); a full row says its window and session too
      return rows.split('\n').filter(Boolean).map((r) => (r.split(' ').length === 3 ? `1 ${r} seat` : r)).join('\n') + '\n';
    },
    readText: (p) => {
      const m = p.match(/^\/proc\/(\d+)\/task\/(\d+)\/children$/);
      if (!m || procs[m[1]]?.tasks[m[2]] === undefined) throw new Error('ENOENT ' + p);
      calls.children++;
      return procs[m[1]].tasks[m[2]];
    },
    readDir: (p) => {
      let m = p.match(/^\/proc\/(\d+)\/task$/);
      if (m) { if (!procs[m[1]]) throw new Error('ENOENT'); return Object.keys(procs[m[1]].tasks); }
      m = p.match(/^\/proc\/(\d+)\/fd$/);
      if (m) { if (!procs[m[1]]) throw new Error('ENOENT'); return Object.keys(procs[m[1]].fds || {}); }
      throw new Error('ENOENT ' + p);
    },
    readLink: (p) => {
      const m = p.match(/^\/proc\/(\d+)\/fd\/(\d+)$/);
      const v = m && procs[m[1]]?.fds?.[m[2]];
      if (!v) throw new Error('ENOENT'); return v;
    },
    now: () => t,
  };
  setPaneProbeDeps(d);
  return { calls, advance: (ms: number) => { t += ms; }, procs };
}

const TWO_PANES = '100 %7 0\n200 %9 1\n';
const GEMINI_HOST = {
  '100': { tasks: { '100': '300 ', '101': '301' } },          // pane shell; a 2nd thread forked 301
  '300': { tasks: { '300': '' }, fds: { '0': '/dev/null', '1': 'pipe:[1]' } },
  '301': { tasks: { '301': '' }, fds: { '5': `/home/x/.gemini/antigravity-cli/brain/${CID}/x.jsonl` } },
  '200': { tasks: { '200': '' } },
};

test('same panes as the two old calls: first pane pid (list-panes), active pane id (display-message)', () => {
  host(TWO_PANES, GEMINI_HOST);
  assert.deepEqual(paneInfo('seat'), { panePid: '100', paneId: '9' });
});

test('one pane: its pid and id; no active flag falls back to the first pane', () => {
  host('100 %7 0\n', GEMINI_HOST);
  assert.deepEqual(paneInfo('seat'), { panePid: '100', paneId: '7' });
});

test('children of EVERY thread, as pgrep -P lists them; a gone pid is null', () => {
  host(TWO_PANES, GEMINI_HOST);
  assert.deepEqual(childPids('100'), ['300', '301']);
  assert.deepEqual(childPids('200'), []);
  assert.equal(childPids('999'), null);
});

test('Gemini sid comes from a child fd (found on the 2nd thread\'s child)', () => {
  host(TWO_PANES, GEMINI_HOST);
  assert.equal(liveGeminiSid('seat'), CID);
});

test('no Gemini child: null (a claude-shaped pane)', () => {
  host(TWO_PANES, { '100': { tasks: { '100': '300' } }, '300': { tasks: { '300': '' }, fds: { '3': '/home/x/.claude/projects/p/s.jsonl' } }, '200': { tasks: { '200': '' } } });
  assert.equal(liveGeminiSid('seat'), null);
});

test('CACHE: 20 polls inside the TTL = ONE tmux call and one /proc scan; after the TTL, asked again', () => {
  const h = host(TWO_PANES, GEMINI_HOST);
  for (let i = 0; i < 20; i++) { assert.equal(liveGeminiSid('seat'), CID); paneInfo('seat'); }
  assert.equal(h.calls.tmux, 1);
  assert.equal(h.calls.children, 2);                         // the one scan read both threads' children
  h.advance(TTL_MS + 1);
  liveGeminiSid('seat');
  assert.equal(h.calls.tmux, 2);
});

test('CACHE: a rotated Gemini (its process gone) is not served from the cache, inside the TTL', () => {
  const h = host(TWO_PANES, GEMINI_HOST);
  assert.equal(liveGeminiSid('seat'), CID);
  const NEXT = 'cccccccc-0000-4000-8000-00000000000c';
  delete h.procs['301'];                                       // the old gemini exited; a new one started
  h.procs['100'].tasks['101'] = '302';
  h.procs['302'] = { tasks: { '302': '' }, fds: { '5': `/home/x/.gemini/antigravity-cli/brain/${NEXT}/x.jsonl` } };
  assert.equal(liveGeminiSid('seat'), NEXT);
});

test('CACHE: a dead pane process is asked of tmux again at once, inside the TTL', () => {
  const h = host(TWO_PANES, GEMINI_HOST);
  paneInfo('seat');
  delete h.procs['100'];                                       // pane respawned / killed
  paneInfo('seat');
  assert.equal(h.calls.tmux, 2);
});

test('CACHE: no tmux server is cached for MISS_TTL_MS, then asked again', () => {
  const h = host('ERR', GEMINI_HOST);
  for (let i = 0; i < 3; i++) assert.deepEqual(paneInfo('gone'), { panePid: null, paneId: null });
  assert.equal(h.calls.tmux, 1);
  h.advance(MISS_TTL_MS + 1);
  assert.deepEqual(paneInfo('gone'), { panePid: null, paneId: null });
  assert.equal(h.calls.tmux, 2);
});

test('CONTROL (cache off = old cost): 20 polls at TTL+1 apart = 20 tmux calls', () => {
  const h = host(TWO_PANES, GEMINI_HOST);
  for (let i = 0; i < 20; i++) { liveGeminiSid('seat'); h.advance(TTL_MS + 1); }
  assert.equal(h.calls.tmux, 20);
});

// ---- API forks (gm 2026-12-03): one `list-panes -a` per pass, not one `list-panes -t` per registry seat ----
test('FORKS: a pass over 835 registry seats (most with no session) costs ONE tmux call', () => {
  const h = host('1 100 %7 1 live-seat\n', GEMINI_HOST);
  for (let i = 0; i < 835; i++) paneInfo(`retired-seat-g${i}`);
  assert.deepEqual(paneInfo('live-seat'), { panePid: '100', paneId: '7' });
  assert.equal(h.calls.tmux, 1);
});

test('FORKS: many dead panes in one pass force ONE new snapshot, not one each', () => {
  const rows = Array.from({ length: 50 }, (_, i) => `1 ${9000 + i} %${i} 1 dead-${i}`).join('\n');
  const h = host(rows, GEMINI_HOST);                          // no /proc entry for any 90xx pid: all dead
  for (let i = 0; i < 50; i++) paneInfo(`dead-${i}`);
  assert.equal(h.calls.tmux, 2);                               // the pass's snapshot + one forced by the dead panes
  h.advance(MISS_TTL_MS + 1);
  for (let i = 0; i < 50; i++) paneInfo(`dead-${i}`);
  assert.equal(h.calls.tmux, 4);                               // aged out: the same again, never 50
});

test('SNAPSHOT: exact session names (no -t prefix match), current window only, names with spaces', () => {
  host([
    '1 100 %7 1 orchestraos-builder-g84',
    '0 200 %8 1 seat two',                                     // a window that is not current: ignored
    '1 300 %9 0 seat two',
    '1 301 %10 1 seat two',
  ].join('\n'), { '100': { tasks: { '100': '' } }, '200': { tasks: { '200': '' } }, '300': { tasks: { '300': '' } } });
  assert.equal(paneGone('orchestraos-builder'), true);
  assert.deepEqual(paneInfo('orchestraos-builder-g84'), { panePid: '100', paneId: '7' });
  assert.deepEqual(paneInfo('seat two'), { panePid: '300', paneId: '10' });
});

test('SNAPSHOT: the session name is the last field of the format', () => {
  assert.match(SNAPSHOT_FORMAT, /^#\{window_active\} #\{pane_pid\} #\{pane_id\} #\{pane_active\} #\{session_name\}$/);
});

test('SNAPSHOT: a dead pane (tmux prints pid -1) is kept, as `list-panes -t` kept it', () => {
  // grok first pass #817 (msg_a54ba113): a digits-only pid dropped the row, so a window whose only pane was dead read
  // as gone, and a dead ACTIVE pane next to a live one never gave its id
  host(['1 -1 %3 1 only-dead', '1 100 %4 0 mixed', '1 -1 %5 1 mixed'].join('\n'), { '100': { tasks: { '100': '' } } });
  assert.equal(paneGone('only-dead'), false);
  assert.deepEqual(paneInfo('only-dead'), { panePid: '-1', paneId: '3' });
  assert.deepEqual(paneInfo('mixed'), { panePid: '100', paneId: '5' });
});
