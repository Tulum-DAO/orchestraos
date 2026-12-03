/**
 * paneProbe.ts: what the transcript route learns from a seat's tmux pane, without forking per poll.
 *
 * The operator asked for lower API CPU (2026-10-15): every transcript poll (phone/web, every few
 * seconds, per seat) forked `tmux list-panes` + `pgrep -P` (liveGeminiSid) and `tmux display-message`
 * (hookEventSid). Now:
 *  - ONE tmux call gives both answers (first pane's pid, active pane's id: the same panes the two old
 *    calls picked), from one snapshot of every session (below). A cached pane whose process is gone
 *    (/proc/<pid> missing: a respawned or killed pane) is asked of tmux again at once.
 *  - a MISS (no such window: an agent with no tmux session, like the assistant, or a retired seat whose page
 *    is still open) is answered from the snapshot, so an open page asks tmux at most once per MISS_TTL_MS, and
 *    tmux's own "can't find window" line is never let through to the API's log (stderr ignored).
 *    A missing hook-event file is NOT staleness: codex/gemini panes never write one.
 *  - the pane's children come from /proc/<pid>/task/<tid>/children (every thread, as pgrep -P saw them),
 *    a file read, not a fork.
 *  - a resolved Gemini conversation id is cached per session for TTL_MS too (hits only), and only
 *    while the process that has it open is alive.
 *  - what the cache does NOT notice inside TTL_MS: the active pane switching while the old pane's
 *    process lives on, or a tmux session name reused while its old first pane is still alive. Either
 *    shows at most TTL_MS late; the pane's process dying is noticed at once.
 * API forks (gm 2026-12-03): the library index resolves every registry seat (835 names, most retired) once a
 * minute, so a per-session `list-panes -t` forked ~230 times a minute (a 1.3 GB node process each time). Now ONE
 * `list-panes -a` snapshot answers every session for MISS_TTL_MS: a seat with no session costs nothing more, and a
 * session is matched by its exact name (tmux's -t also took a unique prefix). A dead cached pane forces one new
 * snapshot; a snapshot taken that way is not forced again until it ages out, so many dead panes in one pass cost
 * one fork, not one each. /usr/bin/tmux is called directly (the ~/bin wrapper is a bash exec on top).
 * `deps` is swappable so tests count tmux calls; production uses the real ones.
 */
import { execFileSync } from 'child_process';
import { existsSync, readFileSync, readdirSync, readlinkSync } from 'fs';

export const TTL_MS = 10_000;
export const MISS_TTL_MS = 5_000;
/** stderr ignored: a missing window is an answer here (nulls), not a line for the API's log. */
export const TMUX_EXEC = { timeout: 2000, stdio: ['ignore', 'pipe', 'ignore'] as ['ignore', 'pipe', 'ignore'] };

export interface PaneDeps {
  tmux(args: string[]): string;
  readText(path: string): string;
  readDir(path: string): string[];
  readLink(path: string): string;
  now(): number;
}

const TMUX_BIN = existsSync('/usr/bin/tmux') ? '/usr/bin/tmux' : 'tmux';
/** One row per pane of every session's current window; the session name last (it may hold spaces). */
export const SNAPSHOT_FORMAT = '#{window_active} #{pane_pid} #{pane_id} #{pane_active} #{session_name}';

const REAL: PaneDeps = {
  tmux: (args) => execFileSync(TMUX_BIN, args, TMUX_EXEC).toString(),
  readText: (p) => readFileSync(p, 'utf-8'),
  readDir: (p) => readdirSync(p),
  readLink: (p) => readlinkSync(p),
  now: () => Date.now(),
};

let deps: PaneDeps = REAL;
type Pane = { panePid: string; paneId: string | null };
/** The last `list-panes -a`: session -> its current window's first pane pid + active pane id. */
let snap: { at: number; forced: boolean; bySession: Map<string, Pane> } | null = null;
let forceNext = false;                           // forgetPane dropped the snapshot: the next one counts as forced
const geminiSids = new Map<string, { at: number; sid: string; pid: string }>();

/** Tests only: swap the deps (null = real) and start from empty caches. */
export function setPaneProbeDeps(d: PaneDeps | null): void {
  deps = d ?? REAL;
  snap = null;
  forceNext = false;
  geminiSids.clear();
}

function takeSnapshot(forced: boolean): Map<string, Pane> {
  const bySession = new Map<string, Pane & { activeSeen: boolean }>();
  let out = '';
  try { out = deps.tmux(['list-panes', '-a', '-F', SNAPSHOT_FORMAT]); }
  catch { /* no tmux server: every session is missing until the snapshot ages out */ }
  for (const line of out.split('\n')) {
    const m = line.match(/^(\d) (-?\d+) %?(\S*) (\d) (.+)$/);
    if (!m || m[1] !== '1') continue;                // only the current window, as `list-panes -t <session>` lists
    const [, , pid, id, isActive, session] = m;
    const had = bySession.get(session);
    if (!had) bySession.set(session, { panePid: pid, paneId: id || null, activeSeen: isActive === '1' });
    else if (isActive === '1' && !had.activeSeen) Object.assign(had, { paneId: id || null, activeSeen: true });
  }
  snap = { at: deps.now(), forced, bySession };
  forceNext = false;
  return bySession;
}

/** First pane's pid + active pane's id (without the %) for a tmux session name, or nulls. */
export function paneInfo(tmuxSession: string): { panePid: string | null; paneId: string | null } {
  const bySession = snap && deps.now() - snap.at < MISS_TTL_MS ? snap.bySession : takeSnapshot(forceNext);
  let hit = bySession.get(tmuxSession);
  if (hit && !alive(hit.panePid) && !snap!.forced) hit = takeSnapshot(true).get(tmuxSession);
  return hit ? { panePid: hit.panePid, paneId: hit.paneId } : { panePid: null, paneId: null };
}

function alive(pid: string): boolean {
  try { deps.readDir(`/proc/${pid}/task`); return true; } catch { return false; }
}

/** The cached pane turned out stale: ask tmux again on the next poll (once per snapshot: see the header). */
export function forgetPane(tmuxSession: string): void {
  geminiSids.delete(tmuxSession);
  if (snap && !snap.forced) { snap = null; forceNext = true; }
}

/** No tmux window by that name (from the same cache: at most one tmux call per MISS_TTL_MS for a missing one). */
export function paneGone(tmuxSession: string): boolean {
  return paneInfo(tmuxSession).panePid === null;
}

/** Child pids of `pid` across all its threads (what `pgrep -P pid` lists), or null if pid is gone. */
export function childPids(pid: string): string[] | null {
  let tids: string[];
  try { tids = deps.readDir(`/proc/${pid}/task`); } catch { return null; }
  const out: string[] = [];
  for (const tid of tids) {
    try { out.push(...deps.readText(`/proc/${pid}/task/${tid}/children`).trim().split(/\s+/).filter(Boolean)); }
    catch { /* thread exited between readdir and read */ }
  }
  return out;
}

/** Live Antigravity / Gemini conversation id, from the fds of the pane's child processes. */
export function liveGeminiSid(tmuxSession: string): string | null {
  const hit = geminiSids.get(tmuxSession);
  // A hit holds only while the process that had the conversation open is alive: a rotated or
  // restarted Gemini is looked up again at once, never served for the rest of the TTL.
  if (hit && deps.now() - hit.at < TTL_MS && alive(hit.pid)) return hit.sid;
  geminiSids.delete(tmuxSession);
  const { panePid } = paneInfo(tmuxSession);
  if (!panePid) return null;
  const kids = childPids(panePid);
  if (kids === null) { forgetPane(tmuxSession); return null; }
  for (const pid of kids) {
    let fds: string[];
    try { fds = deps.readDir(`/proc/${pid}/fd`); } catch { continue; }
    for (const fd of fds) {
      try {
        const m = deps.readLink(`/proc/${pid}/fd/${fd}`).match(/antigravity-cli\/(?:presence|brain)\/([0-9a-f-]{36})/);
        if (m && m[1]) { geminiSids.set(tmuxSession, { at: deps.now(), sid: m[1], pid }); return m[1]; }
      } catch { /* fd closed */ }
    }
  }
  return null;
}

/** A process's argv from /proc/<pid>/cmdline (empty when it is gone). Public: the Grok probe's
 *  "is this the grok binary" check, read through the same deps so tests never touch real pids. */
export function procArgv(pid: string): string[] {
  try { return deps.readText(`/proc/${pid}/cmdline`).split('\0').filter(Boolean); }
  catch { return []; }
}
