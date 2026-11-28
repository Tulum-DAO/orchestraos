/**
 * The gateway computes each agent's status chip ONCE (scripts/agent_chip.py, docs/AGENT_CHIP.md);
 * /api/agents attaches it by id so the dashboard draws exactly what iOS, the Watch and the Mac grid
 * draw. Never blocks a poll: it serves the last good answer and refreshes in the background.
 * A later body that omits or nulls context_left_pct keeps the last known reading for that id.
 * The status-stream poller also ingests the same /agents body so chips stay fresh without
 * waiting for GET /api/agents.
 */
import { readGatewayToken } from './gateway-token.js';
import { gatewayUrl } from './gateway-url.js';

export interface Chip {
  name: string;
  kind: 'agent' | 'service' | 'external';
  provider: string | null;
  model_label: string | null;
  /** null only for kind external: its liveness is not knowable here. */
  status: 'working' | 'needs_you' | 'idle' | 'down' | null;
  context_left_pct: number | null;
}

export interface ChipDeps {
  token: () => string;
  gatewayUrl: () => string;
  fetchJson: (url: string, init: RequestInit, timeoutMs: number) => Promise<{ status: number; body: any }>;
  now: () => number;
}

export const CHIP_TTL_MS = 5000;
/** Kept for callers/tests: we no longer drop the last good map at this age (context would
 *  disappear). Refresh still runs in the background; a down gateway keeps the last chips. */
export const CHIP_MAX_AGE_MS = 30000;
const STATUSES = new Set(['working', 'needs_you', 'idle', 'down']);
const KINDS = new Set(['agent', 'service', 'external']);

export function defaultChipDeps(): ChipDeps {
  return {
    token: readGatewayToken,
    gatewayUrl: () => gatewayUrl(),
    fetchJson: async (url, init, timeoutMs) => {
      const r = await fetch(url, { ...init, signal: AbortSignal.timeout(timeoutMs) });
      return { status: r.status, body: await r.json().catch(() => null) };
    },
    now: () => Date.now(),
  };
}

/** id -> chip from a gateway /agents body; rows without a well-formed chip are skipped. */
export function chipsFromAgents(body: any): Map<string, Chip> {
  const out = new Map<string, Chip>();
  for (const r of Array.isArray(body?.agents) ? body.agents : []) {
    const c = r?.chip;
    if (typeof r?.id !== 'string' || !c || typeof c !== 'object' || !KINDS.has(c.kind)) continue;
    if (!(STATUSES.has(c.status) || (c.kind === 'external' && c.status === null))) continue;
    out.set(r.id, c as Chip);
  }
  return out;
}

function contextLeftOk(v: unknown): v is number {
  return typeof v === 'number' && Number.isFinite(v) && v >= 0 && v < 100;
}

/** Keep the previous context_left_pct when the new chip omits or nulls it. */
export function mergeChips(prev: Map<string, Chip>, next: Map<string, Chip>): Map<string, Chip> {
  const out = new Map<string, Chip>();
  for (const [id, c] of next) {
    const p = prev.get(id);
    if (!contextLeftOk(c.context_left_pct) && contextLeftOk(p?.context_left_pct)) {
      out.set(id, { ...c, context_left_pct: p!.context_left_pct });
    } else {
      out.set(id, c);
    }
  }
  return out;
}

export function createChipSource(deps: ChipDeps = defaultChipDeps()) {
  let chips = new Map<string, Chip>();
  let at = -Infinity;
  let inflight: Promise<void> | null = null;

  function ingest(body: any): void {
    chips = mergeChips(chips, chipsFromAgents(body));
    at = deps.now();
  }

  async function refresh(): Promise<void> {
    const token = deps.token();
    if (!token) return;
    try {
      const { status, body } = await deps.fetchJson(`${deps.gatewayUrl()}/agents`,
        { method: 'GET', headers: { Authorization: `Bearer ${token}` } }, 3000);
      if (status === 200) ingest(body);
    } catch { /* keep the last good answer */ }
  }

  /** The current chips; kicks a background refresh when older than CHIP_TTL_MS.
   *  Always returns the last good map — never drops it because of age. */
  function current(): Map<string, Chip> {
    const age = deps.now() - at;
    if (age > CHIP_TTL_MS && !inflight) {
      inflight = refresh().finally(() => { inflight = null; });
    }
    return chips;
  }

  return { current, refresh, ingest };
}

export const gatewayChips = createChipSource();
