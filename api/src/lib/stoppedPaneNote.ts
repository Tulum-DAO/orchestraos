/**
 * GET /api/agents: what a session that is up but holds no agent CLI is running, without blocking the request.
 *
 * Say what IS true: the session is up (so never Spawn a second one; open it). An operator read "red dot + Spawn"
 * as a dead gm while `tmux ls` showed it attached, its pane running a nested tmux client. The route used to ask tmux
 * inline (a sync 3 s call per such session), which stalled the list and the event loop, so live dropped the line.
 * Here the answer comes from a short cache, and a missing or stale entry is refreshed in the background: the first
 * list after a seat stops says "CLI not detected", the next one names the command.
 */
export const PANE_NOTE_TTL_MS = 30_000;

export type PaneProbe = (session: string) => Promise<string | null>;

export interface PaneNote {
  pane_command: string | null;
  activity: string;
}

export function paneNoteActivity(cmd: string | null): string {
  return cmd ? `Session up, but its screen is running ${cmd}, not the agent CLI` : 'Session up, CLI not detected';
}

export function createPaneNotes(probe: PaneProbe, now: () => number = Date.now) {
  const known = new Map<string, { cmd: string | null; at: number }>();
  const inFlight = new Set<string>();

  function refresh(session: string): void {
    if (inFlight.has(session)) return;
    inFlight.add(session);
    probe(session)
      .then((cmd) => { known.set(session, { cmd, at: now() }); })
      .catch(() => { /* keep what we had */ })
      .finally(() => { inFlight.delete(session); });
  }

  /** Never awaits tmux: returns what is cached now and refreshes a missing or stale entry for the next call. */
  function note(session: string): PaneNote {
    const hit = known.get(session);
    if (!hit || now() - hit.at > PANE_NOTE_TTL_MS) refresh(session);
    const cmd = hit ? hit.cmd : null;
    return { pane_command: cmd, activity: paneNoteActivity(cmd) };
  }

  return { note };
}
