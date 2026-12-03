import { execFile, execFileSync } from 'child_process';

interface TmuxSession {
  name: string;
  created: string;
}

function parseSessions(raw: string): TmuxSession[] {
  return raw
    .trim()
    .split('\n')
    .filter(Boolean)
    .map((line) => {
      const [name, epoch] = line.split('|');
      return {
        name: name || '',
        created: epoch ? new Date(parseInt(epoch, 10) * 1000).toISOString() : '',
      };
    });
}

function execTmux(args: string[], timeout: number): Promise<string> {
  return new Promise((resolve, reject) => {
    execFile('tmux', args, { timeout, encoding: 'utf-8' }, (err, stdout) => {
      if (err) reject(err);
      else resolve(String(stdout || ''));
    });
  });
}

export function getTmuxSessions(): TmuxSession[] {
  try {
    const raw = execFileSync('tmux', ['list-sessions', '-F', '#{session_name}|#{session_created}'], {
      timeout: 5000,
      encoding: 'utf-8',
    });
    return parseSessions(raw);
  } catch {
    // tmux not running or no sessions
    return [];
  }
}

/** Async variant: does not block the API event loop (GET /api/agents used the sync form and could stall for seconds). */
export async function getTmuxSessionsAsync(): Promise<TmuxSession[]> {
  try {
    return parseSessions(await execTmux(['list-sessions', '-F', '#{session_name}|#{session_created}'], 5000));
  } catch {
    return [];
  }
}

export function getTmuxSessionNames(): Set<string> {
  const sessions = getTmuxSessions();
  return new Set(sessions.map((s) => s.name));
}

export async function getTmuxSessionNamesAsync(): Promise<Set<string>> {
  const sessions = await getTmuxSessionsAsync();
  return new Set(sessions.map((s) => s.name));
}

export function isAgentAlive(sessionName: string): boolean {
  try {
    execFileSync('tmux', ['has-session', '-t', sessionName], {
      timeout: 3000,
      encoding: 'utf-8',
    });
    return true;
  } catch {
    return false;
  }
}

/**
 * What a session's pane is running right now (tmux #{pane_current_command}), or null.
 * For the "session up, CLI not detected" case, so the operator reads the actual fact ("its
 * screen is running tmux") instead of a bare red dot (operator report 2026-10-08: gm's pane
 * ran a nested tmux client). Exact-match target (`=name`), so "gm" never resolves to a prefix.
 */
export function paneCommand(sessionName: string): string | null {
  try {
    const out = execFileSync('tmux', ['display-message', '-p', '-t', `=${sessionName}:`, '#{pane_current_command}'], {
      timeout: 3000,
      encoding: 'utf-8',
    }).trim();
    return out || null;
  } catch {
    return null;
  }
}

export async function paneCommandAsync(sessionName: string): Promise<string | null> {
  try {
    const out = (await execTmux(['display-message', '-p', '-t', `=${sessionName}:`, '#{pane_current_command}'], 3000)).trim();
    return out || null;
  } catch {
    return null;
  }
}
