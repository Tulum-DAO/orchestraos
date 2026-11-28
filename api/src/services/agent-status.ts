/**
 * agent-status.ts — bridge to the canonical v2 state detector
 * (scripts/agent-status.py, agent-state-truth 2026-08-09).
 *
 * Status is read from the local watch gateway (127.0.0.1:9091), which already
 * runs the same detector. This API runs `agent-status.py --all` ONLY when the
 * gateway cannot be reached, at most once per FALLBACK_MIN_GAP_MS (30s).
 *
 * Why: a full-fleet scan on this host costs tens of seconds (tmux + ps per
 * seat). Public main's 3s cache TTL re-ran that scan almost continuously and
 * stalled GET /api/agents. The frozen tree at scripts/agent-orchestra already
 * fixed this on 2026-10-07 (gm msg_01daf057); this ports that logic forward.
 * Must be re-applied after a public pull.
 *
 * GET /api/agents never waits for a fallback scan: getDetectorStates races the
 * refresh against raceMs (default 250ms) and serves the last snapshot.
 */
import { fileURLToPath } from 'url';
import { execFile } from 'child_process';
import { join, dirname } from 'path';
import { readGatewayToken } from '../lib/gateway-token.js';
import { gatewayUrl } from '../lib/gateway-url.js';
import { gatewayChips } from '../lib/gatewayChips.js';

export interface DetectorStatus {
  session: string;
  state: string;            // working|thinking|idle|stopped|waiting_permission|stranded_input|stalled|unknown
  activity: string;
  tool?: string;
  model?: string;
  context_pct?: string;
  confidence?: string;      // hook|screen|screen+hook|process
  state_age_s?: number;
  stranded?: { text: string; age_s: number };
  process?: { pid: number | null; cpu: number; rss_mb: number; uptime: string };
  [key: string]: unknown;
}

/**
 * The detector is CODE, not data. Used only for the gateway-down fallback scan.
 * Resolution order: ORCHESTRA_SCRIPTS_DIR > ORCHESTRA_ROOT > this checkout.
 */
export function resolveDetectorPath(env: Record<string, string | undefined>, moduleUrl: string): string {
  if (env.ORCHESTRA_SCRIPTS_DIR) return join(env.ORCHESTRA_SCRIPTS_DIR, 'agent-status.py');
  if (env.ORCHESTRA_ROOT) return join(env.ORCHESTRA_ROOT, 'scripts', 'agent-status.py');
  const here = dirname(fileURLToPath(moduleUrl));
  return join(here, '..', '..', '..', 'scripts', 'agent-status.py');
}
const DETECTOR = resolveDetectorPath(process.env, import.meta.url);
const SCAN_TIMEOUT_MS = 120_000;

const GATEWAY_TTL_MS = Number(process.env.AGENT_STATUS_GW_TTL_MS) || 2_000;   // absorbs browser polls
const FALLBACK_MIN_GAP_MS = 30_000;
const MENU_FETCH_MAX = 12;
// Menus read from seats' screens, shared by the 1 s stream poller and the /api/agents list (gm 2026-11-22): the list's
// rows carried has_pending_menu with pending_menu null, so a question the stream missed was nowhere. A read is reused
// for this long; past it a seat's old question is never attached, and the list path reads it again (once per TTL).
const MENU_SHARE_TTL_MS = 10_000;
const menuShare = new Map<string, { at: number; menu: unknown }>();

// Kept so agent-status.lag.test.ts still typechecks after this overlay. The live
// path no longer event-busts into a full-fleet scan; the gateway is the source.
const CACHE_TTL_MS = Number(process.env.AGENT_STATUS_TTL_MS) || 3_000;

/** Gateway app-state -> the detector words the rest of the API and the web expect. */
const FROM_GATEWAY: Record<string, string> = { waiting: 'waiting_permission', stranded: 'stranded_input' };

/** One gateway /agents row as a DetectorStatus, or null for a row that is not a live session. */
export function gatewayRowToStatus(row: any): DetectorStatus | null {
  if (!row || typeof row !== 'object' || !row.tmux_session) return null;
  // The gateway's no-session rows (registered agents with no tmux, state crashed/offline) carry no
  // detector fields at all; the detector's own --all never listed them either. Never mark them alive.
  if (!('confidence' in row)) return null;
  const ctx = row.context_pct;
  const st: DetectorStatus = {
    session: String(row.tmux_session),
    state: FROM_GATEWAY[row.state] || row.state || 'unknown',
    activity: row.activity || '',
    tool: row.tool || '',
    model: row.model || undefined,
    context_pct: typeof ctx === 'number' ? `${ctx}%` : (typeof ctx === 'string' ? ctx : ''),
    confidence: row.confidence ?? undefined,
    state_age_s: row.state_age_s ?? undefined,
    process: { pid: null, cpu: Number(row.cpu) || 0, rss_mb: 0, uptime: '' },
    source: 'gateway',
  };
  if (row.id) st.agent_id = String(row.id);
  if (row.stranded_text) st.stranded = { text: String(row.stranded_text), age_s: Number(row.stranded_age_s) || 0 };
  if (row.has_pending_menu) st.has_pending_menu = true;
  return st;
}

/** Swappable boundaries, so the tests prove what runs (and that the scan does NOT). */
export const statusDeps = {
  fetch: (url: string, init?: any): Promise<any> => fetch(url, init),
  // Official reader: WATCH_GATEWAY_TOKEN_FILE, else <data>/state/watch-gateway-token,
  // else ~/.config/jarvis/watch-gateway-token. Never log the value.
  readToken: (): string => readGatewayToken(),
  runScan: (): Promise<DetectorStatus[] | null> => new Promise((resolve) => {
    execFile('python3', [DETECTOR, '--all'], { timeout: SCAN_TIMEOUT_MS, maxBuffer: 8 * 1024 * 1024 },
      (err, stdout) => {
        try {
          if (err || !stdout) return resolve(null);
          const arr = JSON.parse(stdout) as DetectorStatus | DetectorStatus[];
          resolve(Array.isArray(arr) ? arr : [arr]);
        } catch { resolve(null); }
      });
  }),
  now: (): number => Date.now(),
};

/** Fresh read of the local gateway's /agents. Used by the shared status-stream poller. Never logs the token.
 *  The 1s stream poller passes includeMenus:false — fetching up to MENU_FETCH_MAX /agent-screen
 *  rows every second was the main API CPU cost when many seats had a pending menu. /api/agents
 *  still fetches menus (default). */
export function fetchGatewayStates(opts?: { includeMenus?: boolean }): Promise<Map<string, DetectorStatus> | null> {
  return fromGateway(opts?.includeMenus !== false).then((map) => {
    // This cache is the /api/agents list's too: keep the menus already read, without reading a screen per second.
    if (map) { sharedMenusFor(map); cache = { at: statusDeps.now(), eventMtime: cache.eventMtime, data: map }; }
    return map;
  });
}

/** Attaches each flagged seat's shared menu when it is fresh; returns the flagged seats with no fresh read. */
function sharedMenusFor(map: Map<string, DetectorStatus>): string[] {
  const now = statusDeps.now();
  const stale: string[] = [];
  for (const st of map.values()) {
    if (!st.has_pending_menu) continue;
    const got = menuShare.get(st.session);
    if (got && now - got.at < MENU_SHARE_TTL_MS) { if (got.menu) st.pending_menu = got.menu; } else stale.push(st.session);
  }
  return stale;
}

async function fromGateway(includeMenus = true): Promise<Map<string, DetectorStatus> | null> {
  const token = statusDeps.readToken();
  if (!token) return null;
  const headers = { Authorization: `Bearer ${token}` };
  try {
    const r = await statusDeps.fetch(`${gatewayUrl()}/agents`, { headers, signal: AbortSignal.timeout(8000) });
    if (!r || !r.ok) return null;
    const body = await r.json();
    try { gatewayChips.ingest(body); } catch { /* keep last chips */ }
    const rows: any[] = Array.isArray(body?.agents) ? body.agents : [];
    const map = new Map<string, DetectorStatus>();
    for (const row of rows) { const st = gatewayRowToStatus(row); if (st) map.set(st.session, st); }
    if (includeMenus) {
      const menus = [...map.values()].filter((st) => st.has_pending_menu).slice(0, MENU_FETCH_MAX);
      await Promise.all(menus.map(async (st) => {
        try {
          const s = await statusDeps.fetch(
            `${gatewayUrl()}/agent-screen?session=${encodeURIComponent(st.session)}&lines=1`,
            { headers, signal: AbortSignal.timeout(5000) });
          const j = s && s.ok ? await s.json() : null;
          if (j && j.pending_menu) st.pending_menu = j.pending_menu;
        } catch { /* the badge still shows; the card fills on the next poll */ }
      }));
    }
    return map;
  } catch {
    return null;
  }
}


/** Fetch pending-menu screens for a short, explicit session list. A missing key means the
 *  fetch failed (leave the last computation). A present null means computed: no menu. */
export async function fetchGatewayMenus(sessions: string[]): Promise<Map<string, unknown>> {
  const token = statusDeps.readToken();
  const out = new Map<string, unknown>();
  if (!token || !sessions.length) return out;
  const headers = { Authorization: `Bearer ${token}` };
  await Promise.all(sessions.slice(0, MENU_FETCH_MAX).map(async (session) => {
    try {
      const s = await statusDeps.fetch(
        `${gatewayUrl()}/agent-screen?session=${encodeURIComponent(session)}&lines=1`,
        { headers, signal: AbortSignal.timeout(5000) });
      const j = s && s.ok ? await s.json() : null;
      out.set(session, (j && j.pending_menu) ? j.pending_menu : null);
    } catch { /* uncomputed: caller keeps its last value */ }
  }));
  const at = statusDeps.now();
  for (const [session, menu] of out) menuShare.set(session, { at, menu });
  return out;
}

let cache: { at: number; eventMtime: number; data: Map<string, DetectorStatus> } =
  { at: 0, eventMtime: -1, data: new Map() };
let refreshing: Promise<void> | null = null;
let lastScanAt = 0;

function refresh(): Promise<void> {
  if (refreshing) return refreshing;
  refreshing = (async () => {
    try {
      let map = await fromGateway(false);
      if (map) {
        // The list's menus: the shared reads, and a read of only the flagged seats with none fresh (once per TTL).
        const stale = sharedMenusFor(map);
        if (stale.length) {
          const read = await fetchGatewayMenus(stale);
          for (const [session, menu] of read) { const st = map.get(session); if (st && menu) st.pending_menu = menu; }
        }
      }
      if (!map && statusDeps.now() - lastScanAt >= FALLBACK_MIN_GAP_MS) {
        // Gateway unreachable: our own scan, rate-limited so an outage cannot recreate the load.
        lastScanAt = statusDeps.now();
        const list = await statusDeps.runScan();
        if (list) { map = new Map(); for (const st of list) if (st && st.session) map.set(st.session, st); }
      }
      if (map) cache = { at: statusDeps.now(), eventMtime: cache.eventMtime, data: map };
    } finally {
      refreshing = null;
    }
  })();
  return refreshing;
}

/** Exported for tests: is the snapshot stale at `now` given the newest event mtime? */
export function isStale(c: { at: number; eventMtime: number }, now: number, newestEvent: number): boolean {
  return (now - c.at > CACHE_TTL_MS) || newestEvent !== c.eventMtime;
}

/** Snapshot of detector states keyed by tmux session. Never blocks longer than raceMs:
 *  past the gateway TTL it waits up to raceMs for the refresh (a localhost gateway
 *  read is typically ~8ms), then serves the last good snapshot. A fallback
 *  agent-status.py --all scan is never awaited here. */
export async function getDetectorStates(raceMs = 250): Promise<Map<string, DetectorStatus>> {
  if (statusDeps.now() - cache.at > GATEWAY_TTL_MS) {
    if (raceMs <= 0) {
      void refresh();
    } else {
      let timer: ReturnType<typeof setTimeout> | undefined;
      await Promise.race([refresh(), new Promise((r) => { timer = setTimeout(r, raceMs); })]);
      if (timer) clearTimeout(timer);
    }
  }
  return cache.data;
}

/** Test-only: forget the snapshot. */
export function _resetStatusCache(): void {
  cache = { at: 0, eventMtime: -1, data: new Map() };
  refreshing = null;
  lastScanAt = 0;
  menuShare.clear();
}

export function detectorCacheAgeMs(): number {
  return cache.at ? Date.now() - cache.at : -1;
}

/**
 * Relic-vs-crashed rule for REGISTERED agents with NO tmux session — must
 * match the iOS gateway (watch_gateway.py compute_agents, GM triage
 * 2026-08-09): "crashed" (needs attention) ONLY if the agent last
 * self-reported alive; agents whose own blob says stopped/retired/dead/
 * archived are long-dead registry relics and read "offline".
 */
export const RELIC_SELF_STATES = new Set(['stopped', 'retired', 'dead', 'archived']);

/**
 * The relics that were DELIBERATELY decommissioned, as opposed to merely not
 * running. Every lineage rotation leaves one: rotating `build` to generation 2
 * writes a `build-g2` row with status `retired` and no tmux session, exactly as
 * `gm-g2` was left behind earlier.
 *
 * These used to collapse into `offline`, which reads to every client as "should
 * be running and isn't" — so the dashboard counted two decommissioned records as
 * down agents, and the org chart could pick the retired T0 as its root. Down and
 * retired are different facts and the API has to say which one it means.
 */
export const DECOMMISSIONED_SELF_STATES = new Set(['retired', 'archived']);

export function classifyNoSession(alwaysOn: boolean, selfStatus: string):
    { status: 'crashed' | 'offline' | 'retired'; activity: string } {
  // Checked before always_on: a retired seat is retired whether or not its row
  // still claims always_on — the registry row outlives the decision to run it.
  if (DECOMMISSIONED_SELF_STATES.has(selfStatus)) {
    return { status: 'retired', activity: `Decommissioned (self-reported ${selfStatus})` };
  }
  const relic = RELIC_SELF_STATES.has(selfStatus);
  if (alwaysOn && !relic) {
    return { status: 'crashed', activity: 'No tmux session' };
  }
  return {
    status: 'offline',
    activity: relic ? `Not running (self-reported ${selfStatus})` : 'Not running',
  };
}
