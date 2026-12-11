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
 * inbox and log only. With no readable registry only KNOWN_DAEMONS are left out (a fresh install's agents are not
 * hidden for want of a registry); KNOWN_DAEMONS are left out always.
 */
import fs from 'fs';
import path from 'path';
import { dataDir } from './config.js';

/** Senders that carry a person's own words: the dashboard / app send paths that park a message as mail. */
export const PERSON_SENDERS: ReadonlySet<string> = new Set(['shaw', 'operator', 'web']);

/** Processes that mail seats: left out even when the registry cannot be read. Not the rule (the registry is), its
 *  floor. */
export const KNOWN_DAEMONS: ReadonlySet<string> = new Set([
  'bg-arm-fleet', 'b-fire-watcher', 'fallback-reaper', 'disk-guard', 'alarm-digest', 'card-hygiene',
  'completion-watcher', 'identity-store', 'lineage-daemon', 'fleet-beat-bg', 'codex-respawn', 'bg-beat', 'bg-hydrate',
  'message-router', 'context-collector', 'cpu-guard', 'identity-reconciler', 'approval-loop', 'questionnaire-loop',
  'first-reply', 'memcron', 'auth-tripwire', 'spawn-agent', 'bg-wal-census', 'menu-card-tripwire',
]);

const base = (id: string) => id.replace(/-(?:gen|g)\d+$/, '');

let cache: { file: string; mtimeMs: number; seats: Set<string> } | null = null;

/** The registry's seat ids, re-read only when the file changes; null when there is no readable registry. */
function registeredSeats(): Set<string> | null {
  try {
    const file = path.join(dataDir(), 'registry.json');
    const { mtimeMs } = fs.statSync(file);
    if (cache && cache.file === file && cache.mtimeMs === mtimeMs) return cache.seats;
    const reg = JSON.parse(fs.readFileSync(file, 'utf-8'));
    const agents = reg && typeof reg === 'object' ? (reg.agents ?? null) : null;
    if (!agents || typeof agents !== 'object') return null;
    cache = { file, mtimeMs, seats: new Set(Object.keys(agents)) };
    return cache.seats;
  } catch {
    return null;
  }
}

/** Whether mail from `sender` may be drawn in a chat (see the header). */
export function humanFacingSender(sender: unknown): boolean {
  const from = String(sender ?? '').trim();
  if (!from) return true;                       // no sender to judge (a pasted envelope): the line's own rules decide
  if (KNOWN_DAEMONS.has(from)) return false;
  if (PERSON_SENDERS.has(from)) return true;
  const seats = registeredSeats();
  if (!seats) return true;
  return seats.has(from) || seats.has(base(from));
}

/** A body that is a JSON object or array (machine output, never a person's words): no person sees it, whoever sent it
 *  (gm msg_d334479b). */
export function isJsonBody(body: unknown): boolean {
  const t = String(body ?? '').trim();
  if (!/^[[{]/.test(t)) return false;
  try { const v = JSON.parse(t); return v !== null && typeof v === 'object'; } catch { return false; }
}
