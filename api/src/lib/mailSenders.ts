/**
 * Whose mail a person sees in an agent's chat (Shaw, 2026-12-10: "I shouldn't ever see this (a user shouldn't ever
 * see this)", a "Message from bg-arm-fleet" bubble with a raw JSON body in gm's chat).
 *
 * Machine mail never draws as a chat bubble, on any surface: the router types every message into the pane the same
 * way ("[MSG from <sender> | <prio>] ..."), so the sender alone tells a seat's message from a process's report. The
 * rule is an ALLOWLIST: a message is drawn only when its sender is
 *   - a registered seat (the registry's agents, a generation alias "<seat>-g<N>" included), or
 *   - a person surface (PERSON_SENDERS: the operator's own words, parked as mail when the seat was busy).
 * Every other sender (a daemon, a cron, a watcher, a loop, a seat no longer registered) stays in the agent's
 * inbox and log only. A seat is in registry.json or, when that file has lost it, a live head in the identity store
 * (which only adds seats; the registry is what turns the allowlist on). With no readable registry only KNOWN_DAEMONS
 * are left out (a fresh install's agents are not hidden for want of a registry); KNOWN_DAEMONS are left out always.
 */
import fs from 'fs';
import path from 'path';
import { dataDir } from './config.js';
import { getCanonicalAgents, identityStoreSig } from '../services/identity-store-reader.js';

/** Senders that carry a person's own words: the dashboard / app send paths that park a message as mail (shaw,
 *  operator, web), the operator's Telegram messages (plugins/telegram), and a client's feedback from the inspect
 *  widget (routes/inspect-feedback.ts). */
export const PERSON_SENDERS: ReadonlySet<string> = new Set(['shaw', 'operator', 'web', 'telegram', 'client-feedback']);

/** Processes that mail seats: left out even when no seat list can be read. Not the rule (the seat list is), its
 *  floor. */
export const KNOWN_DAEMONS: ReadonlySet<string> = new Set([
  'bg-arm-fleet', 'b-fire-watcher', 'fallback-reaper', 'disk-guard', 'alarm-digest', 'card-hygiene',
  'completion-watcher', 'identity-store', 'lineage-daemon', 'fleet-beat-bg', 'codex-respawn', 'bg-beat', 'bg-hydrate',
  'message-router', 'context-collector', 'cpu-guard', 'identity-reconciler', 'approval-loop', 'questionnaire-loop',
  'first-reply', 'memcron', 'auth-tripwire', 'spawn-agent', 'bg-wal-census', 'menu-card-tripwire', 'watch-gateway',
]);

/** A seat's other names: a generation ("<seat>-g<N>", "-gen<N>") and a green ("<seat>-next"), as lineageOf reads them. */
const base = (id: string) => id.replace(/-(?:gen\d+|g\d+|next)$/, '');

/** A file's signature for a cache key: a write that keeps the mtime tick usually changes the size. */
const sigOf = (file: string): string | null => {
  try { const st = fs.statSync(file); return `${st.size}:${st.mtimeMs}`; } catch { return null; }
};

let regCache: { file: string; sig: string; seats: Set<string> | null } | null = null;

/** The registry's seat ids, re-read only when the file changes; null when there is no readable registry. */
function registrySeats(dir: string): Set<string> | null {
  const file = path.join(dir, 'registry.json');
  const sig = sigOf(file);
  if (sig === null) return null;
  if (regCache && regCache.file === file && regCache.sig === sig) return regCache.seats;
  let seats: Set<string> | null = null;
  try {
    const reg = JSON.parse(fs.readFileSync(file, 'utf-8'));
    const agents = reg && typeof reg === 'object' ? reg.agents : null;
    if (agents && typeof agents === 'object') seats = new Set(Object.keys(agents));
  } catch { /* unreadable or half-written: no list */ }
  regCache = { file, sig, seats };
  return seats;
}

const CANON_TTL_MS = 10_000;
let canonCache: { dir: string; sig: string; at: number; seats: Set<string> | null } | null = null;

/** The identity store's live seats (canonical roots and their tmux sessions): registry.json is a projection of it and
 *  can lose a brand-new seat on a foreign checkout of the shared tree (services/identity-store-reader.ts), the store
 *  cannot. Kept under the store's signature, at most CANON_TTL_MS; null with no readable store. */
function canonicalSeats(dir: string): Set<string> | null {
  const sig = identityStoreSig(dir);
  if (!sig) return null;
  if (canonCache && canonCache.dir === dir && canonCache.sig === sig && Date.now() - canonCache.at < CANON_TTL_MS) {
    return canonCache.seats;
  }
  const rows = getCanonicalAgents(dir);
  const seats = rows ? new Set<string>() : null;
  if (rows && seats) for (const [root, r] of Object.entries(rows)) { seats.add(root); if (r?.tmux_session) seats.add(r.tmux_session); }
  canonCache = { dir, sig, at: Date.now(), seats };
  return seats;
}

/** Whether mail from `sender` may be drawn in a chat (see the header). */
export function humanFacingSender(sender: unknown): boolean {
  const from = String(sender ?? '').trim();
  if (!from) return true;                       // no sender to judge (a pasted envelope): the line's own rules decide
  if (KNOWN_DAEMONS.has(from)) return false;
  if (PERSON_SENDERS.has(from)) return true;
  const dir = dataDir();
  const reg = registrySeats(dir);
  if (reg && (reg.has(from) || reg.has(base(from)))) return true;
  if (!reg) return true;                        // no registry: only the known daemons are left out
  const canon = canonicalSeats(dir);            // read only on a registry miss: daemon mail, or a seat the file lost
  return !!canon && (canon.has(from) || canon.has(base(from)));
}

/** A body that is a JSON object or array (machine output, never a person's words): no person sees it, whoever sent it
 *  (gm msg_d334479b). */
export function isJsonBody(body: unknown): boolean {
  const t = String(body ?? '').trim();
  if (!/^[[{]/.test(t)) return false;
  try { const v = JSON.parse(t); return v !== null && typeof v === 'object'; } catch { return false; }
}
