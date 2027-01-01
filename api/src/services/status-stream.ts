/**
 * E4 — same-second agent-status fan-out (status-oscillation-investigation.md).
 *
 * GET /api/status/stream (SSE) pushes a per-seat status DELTA the instant the
 * authoritative realtime file changes, so the app + GM reflect status changes
 * sub-second instead of on a 30s poll.
 *
 * SINGLE-SOURCE-OF-TRUTH GUARDRAIL (DEC-1787826639): telemetryd is the SOLE
 * writer of the v2-detector STATE lane. This service is READ-ONLY — it watches
 * telemetryd's authoritative ~/.orchestra/realtime/status.json and only
 * re-broadcasts its output faster. It NEVER writes status, never watches the
 * raw hook pane files (which would create a competing state source), and never
 * touches telemetryd. Pure additive delivery; the classifier is untouched.
 *
 * Wire protocol:
 *   event: status   data: { seat, status, ts, runtime }   — one per changed seat
 *   event: gone     data: { seat }                          — seat left the file
 *   event: step     data: { seat, text, ts }               — what the seat is doing now ('' = nothing)
 *   event: setting  data: { key, value, changedBy, changedAt }  — an Everyone setting changed (routes/settings.ts)
 *   event: send     data: { seat, client_send_id, state, ts }     — a named send finished (routes/agent-send.ts; no words)
 *                   + { message_id, delivered_at } when a queued (delivered-steer) send went into the agent
 *   event: tray     data: { version, top_id, count, card_fold, changed_at } — the Now tray's fleet-wide top, count
 *                   or "Cards waiting (N)" number changed (the gateway's GET /agents `tray`); a client refetches
 *                   GET /api/away/tray[?agent=]. Never a poll.
 *                   A client ALSO refetches the tray when it connects or reconnects (it may have missed changes); a
 *                   new client is sent the current fingerprint, when this stream holds one, right after the snapshot.
 *
 * HEADLESS SEATS are left out (<data dir>/state/headless-seats.json, scripts/headless_switch.py): telemetryd
 * reads a seat from its pane, and a headless seat's pane holds its supervisor, not the agent, so its words
 * there are not the seat's state. The /api/agents poll reads those seats from their supervisor instead.
 *
 * Steps come from a second realtime file, realtime/steps.json, beside status.json. Its ONE writer is
 * Arturo's service (services/arturo/live_steps.py, which also keeps it to one change per seat every half
 * second); this service only reads it and passes changes on, exactly as it does with status.
 */
import fs from 'fs';
import path from 'path';
import os from 'os';
import chokidar from 'chokidar';
import type { Response } from 'express';
import { dataDir } from '../lib/config.js';
import {
  fetchGatewayStates, fetchGatewayMenus, gatewayTrayFingerprint, menuAnsweredAt, onMenuAnswered, waitingFor,
  type DetectorStatus, type TrayFingerprint,
} from './agent-status.js';
import { gatewayChips } from '../lib/gatewayChips.js';
import {
  buildNeedsYou, countPendingApprovalsByAgent, countPendingQuestionsByAgent, countInboxByAgent,
  detectorNeedsYou, lookupCount, replaceNeedsYou, type NeedsYouCounts,
} from './needs-you-store.js';

const STATUS_FILE =
  process.env.REALTIME_STATUS_FILE ||
  path.join(os.homedir(), '.orchestra', 'realtime', 'status.json');

const STEPS_FILE =
  process.env.REALTIME_STEPS_FILE || path.join(path.dirname(STATUS_FILE), 'steps.json');
/** A step older than this is not "now": a new page is not handed it (the turn that wrote it is long over). */
export const STEP_FRESH_S = 60;

const clients = new Set<Response>();
/** Per client: which seats' last_preview it may read (the caller's scope, as GET /api/agents applies it, taken when it
 *  connected). A client with none gets no preview at all: the stream is one broadcast, the text is not. */
const previewScope = new Map<Response, (id: string) => boolean>();
// last broadcast status per seat, so we only push actual transitions.
const lastStatus = new Map<string, string>();
let watcher: ReturnType<typeof chokidar.watch> | null = null;
let stepWatcher: ReturnType<typeof chokidar.watch> | null = null;
// last step text sent per seat, so only changes go out.
const lastStep = new Map<string, string>();

// Shared gateway poller (one for every SSE client). The gateway has no agent-liveness
// push of its own (/events explicitly excludes it), so we poll /agents about once a
// second and broadcast only diffs. Status words are the detector's, matching GET /api/agents.
const GATEWAY_POLL_MS = Number(process.env.STATUS_GATEWAY_POLL_MS) || 1000;
let gatewayPollTimer: ReturnType<typeof setInterval> | null = null;
let gatewayPolling = false;
let gatewayOk = false;
type LiveEvent = {
  seat: string;
  id?: string;
  status: string;
  ts: number | null;
  runtime?: string | null;
  activity?: string;
  has_pending_menu?: boolean;
  pending_menu?: unknown;
  waiting_for?: 'question' | 'permission' | null;
  needs_you?: NeedsYouCounts;
  tool?: string;
  context_pct?: string;
  context_left_pct?: number;
  /** The seat's newest conversation line (lib/lastPreview.ts), as GET /api/agents rows carry it; only once a preview
   *  source is set (setPreviewSource). */
  last_preview?: PreviewShape | null;
};
type PreviewShape = { text: string; at: string | null; from: 'agent' | 'you' };
/** Where seat previews come from (services/last-preview.ts, wired in server.ts): a map read, and a background refresh. */
export type PreviewSource = { get: (id: string) => PreviewShape | null; refresh: (ids: Iterable<string>) => unknown };
let previewSource: PreviewSource | null = null;
export function setPreviewSource(src: PreviewSource | null): void { previewSource = src; }
/** A working seat's preview is re-read at most this often (a status change re-reads it at once). */
export const PREVIEW_POKE_MS = 5_000;
/** After a status change the seat keeps being re-read this long: the final reply can land after the first re-read. */
export const PREVIEW_SETTLE_MS = 15_000;
const previewPokedAt = new Map<string, number>();
const statusMovedAt = new Map<string, number>();
let lastGatewayFp = new Map<string, string>();
let lastGatewayEvents: LiveEvent[] = [];

/** Seats written to a new SSE client per frame, so the rail can paint the first rows before the rest arrive. */
export const SNAPSHOT_CHUNK = 8;

export type StreamAlerts = {
  approvals_pending: number;
  questionnaires_pending: number;
  inbox_total: number;
  needs_you_total: number;
};
let lastAlerts: StreamAlerts | null = null;
let lastAlertsFp = '';

export function snapshotChunks<T>(seats: T[], size = SNAPSHOT_CHUNK): T[][] {
  const out: T[][] = [];
  for (let i = 0; i < seats.length; i += size) out.push(seats.slice(i, i + size));
  return out.length ? out : [[]];
}

function sumCounts(m: Record<string, number> | undefined): number {
  if (!m) return 0;
  let n = 0;
  for (const v of Object.values(m)) n += Number(v) || 0;
  return n;
}

function writeFlushed(res: Response, payload: string): void {
  res.write(payload);
  const flush = (res as Response & { flush?: () => void }).flush;
  if (typeof flush === 'function') {
    try { flush.call(res); } catch { /* proxy may not buffer */ }
  }
}

/** The event as this client may see it: without last_preview for a seat outside its scope (or with no scope). */
function scopedFor(res: Response, ev: LiveEvent): LiveEvent {
  if (ev.last_preview === undefined) return ev;
  const canSee = previewScope.get(res);
  let ok = false;
  try { ok = !!canSee && canSee(ev.id || ev.seat); } catch { ok = false; }
  if (ok) return ev;
  const { last_preview: _hidden, ...rest } = ev;
  return rest;
}

/** One seat's status event to every client, each with only what its scope allows. */
function sendStatus(ev: LiveEvent): void {
  if (ev.last_preview === undefined) { send(`event: status\ndata: ${JSON.stringify(ev)}\n\n`); return; }
  for (const client of clients) {
    try {
      client.write(`event: status\ndata: ${JSON.stringify(scopedFor(client, ev))}\n\n`);
    } catch {
      clients.delete(client);
      previewScope.delete(client);
    }
  }
}

function writeSnapshotChunks(res: Response, seats: LiveEvent[]): void {
  const chunks = snapshotChunks(seats.map((ev) => scopedFor(res, ev)), SNAPSHOT_CHUNK);
  for (const chunk of chunks) {
    writeFlushed(res, `event: snapshot\ndata: ${JSON.stringify({ seats: chunk, partial: true })}\n\n`);
  }
}

function eventFromDetector(session: string, st: DetectorStatus): LiveEvent {
  const id = typeof st.agent_id === 'string' && st.agent_id ? st.agent_id : undefined;
  // Menu / needs_you fields are filled by the poller only when they were actually computed.
  // Omitting them (rather than sending false/null) lets the client keep its last good value.
  const ev: LiveEvent = {
    seat: session,
    id,
    status: st.state,
    ts: Date.now() / 1000,
    activity: st.activity || '',
    tool: typeof st.tool === 'string' ? st.tool : '',
  };
  if (st.context_pct) ev.context_pct = st.context_pct;
  return ev;
}

/** Which menu is on screen: its question and options. A new question replacing an answered one must change the
 * fingerprint, or the event carrying it never goes out and the chat keeps showing the answered question. */
function menuIdentity(menu: unknown): unknown {
  if (!menu || typeof menu !== 'object') return menu;
  const m = menu as { question?: unknown; context?: unknown; options?: Array<{ n?: unknown; label?: unknown }> };
  const opts = Array.isArray(m.options) ? m.options : [];
  return [m.question ?? '', m.context ?? '', opts.map((o) => [o?.n ?? '', o?.label ?? ''])];
}

export function fingerprint(ev: LiveEvent): string {
  return JSON.stringify({
    status: ev.status,
    activity: ev.activity || '',
    has_pending_menu: ev.has_pending_menu,
    tool: ev.tool || '',
    pending: menuIdentity(ev.pending_menu),
    waiting_for: ev.waiting_for ?? null,
    needs_you: ev.needs_you,
    context_pct: ev.context_pct || '',
    context_left_pct: ev.context_left_pct ?? null,
    last_preview: ev.last_preview === undefined ? undefined : ev.last_preview && [ev.last_preview.text, ev.last_preview.at, ev.last_preview.from],
  });
}

const MENU_TTL_MS = 8_000;
// How long after an answer the stream does not re-read that seat's screen (see pollGatewayOnce).
const ANSWER_SETTLE_MS = 1_500;
const MENU_FETCH_CONCURRENCY = 8;
// flagged: the gateway's own has_pending_menu on the tick the screen was read.
type MenuCacheEntry = { at: number; computed: boolean; has: boolean; menu: unknown; flagged?: boolean };
const menuCache = new Map<string, MenuCacheEntry>();

/** A screen read as cached: `flagged` is the gateway's has_pending_menu on the tick it was read. */
export function menuRead(at: number, menu: unknown, flagged: boolean): MenuCacheEntry {
  return { at, computed: true, has: !!menu || flagged, menu: menu ?? null, flagged };
}

/** A screen read taken at or before the seat's menu was answered shows the answered menu: the poller forgets it. */
export function readBeforeAnswer(cached: MenuCacheEntry | undefined, answeredAt: number | undefined): boolean {
  return !!cached && answeredAt !== undefined && cached.at <= answeredAt;
}

/** A gateway row is a real computation both ways: it carries has_pending_menu only when the detector's sweep saw a
 * menu, so a live row without it is the gateway's "no". A row from anywhere else answers neither way. */
function gatewaySaysNo(st: DetectorStatus): boolean {
  return st.source === 'gateway' && !st.has_pending_menu;
}

export function attachCachedMenu(ev: LiveEvent, st: DetectorStatus, prev: LiveEvent | undefined,
                                 cached: MenuCacheEntry | undefined = menuCache.get(st.session), now = Date.now()): void {
  // Trust the gateway's "no" the way its "yes" is trusted (gm 2026-11-23). Only a fresh screen read taken under that
  // "no" may still show a menu (one that appeared after the sweep). A read from while it said yes, a stale read, or
  // the last event's value is the answered menu: carried forward, it was a dead card and "Needs you 1" on the rail.
  if (gatewaySaysNo(st)) {
    const fresh = !!cached?.computed && cached.flagged === false && now - cached.at < MENU_TTL_MS;
    ev.has_pending_menu = fresh ? cached!.has : false;
    ev.pending_menu = fresh ? (cached!.menu ?? null) : null;
    return;
  }
  if (cached?.computed) {
    ev.has_pending_menu = cached.has || !!st.has_pending_menu;
    // A computed "no menu" is sent as null, not omitted: the client keeps its last pending_menu when the field is
    // missing, and that kept menu is the answered question the chat then shows as still being asked.
    ev.pending_menu = cached.menu ?? null;
    return;
  }
  // Gateway's own has_pending_menu is a real computation even when we have not fetched the screen.
  if (st.has_pending_menu) {
    ev.has_pending_menu = true;
    return;
  }
  // Not a gateway row: carry the last computed value so a skipped fetch never looks like "no menu".
  if (prev && prev.has_pending_menu !== undefined) {
    ev.has_pending_menu = prev.has_pending_menu;
    if (prev.pending_menu !== undefined) ev.pending_menu = prev.pending_menu;
  }
}

/** The seat's menu count for needs_you: the event's own flag once it has one; only an event with no menu answer at
 * all carries the last count (a carried 1 under the gateway's "no" kept the rail at "Needs you 1"). */
export function menuCountFor(ev: LiveEvent, prev: LiveEvent | undefined): number {
  if (ev.has_pending_menu !== undefined) return ev.has_pending_menu ? 1 : 0;
  return prev?.needs_you?.menus ?? 0;
}

/** Whether to re-read a seat's menu this tick. A status change re-reads even a fresh cached copy: the moment an
 * answered menu goes away (or the next question arrives) is a status change, and serving the cached question for
 * up to MENU_TTL_MS after it is the answered question showing as still being asked. */
export function needsMenuRefresh(o: { flagged: boolean; statusChanged: boolean; hadMenu: boolean; stale: boolean }): boolean {
  return (o.flagged || o.statusChanged || o.hadMenu) && (o.stale || o.statusChanged);
}

// An answered menu goes out on the next event now, not on the next tick (agent-status.ts noteMenuAnswered). A tick
// already in flight is not run again: the answer strips the rows it is reading (cache.data), and a read still on the
// wire is stripped when it lands (fetchGatewayStates). A screen read that tick cached before the answer can still
// show the menu for that one tick; the next tick (1 s) drops it, as before this kick.
function kickGatewayPoll(): void {
  if (gatewayPollTimer) void pollGatewayOnce();  // no stream running: nothing to send to
}
onMenuAnswered(kickGatewayPoll);

async function pollGatewayOnce(): Promise<void> {
  if (gatewayPolling) return;
  // No dashboard is listening: keep the last snapshot, don't burn a /agents poll every second.
  if (clients.size === 0 && lastGatewayEvents.length) return;
  gatewayPolling = true;
  try {
    // Status/activity only on this tick. Menus are fetched cheaply for a short, stale, flagged list.
    const map = await fetchGatewayStates({ includeMenus: false, trayListeners: clients.size > 0 });
    if (!map) { gatewayOk = false; return; }
    gatewayOk = true;
    const now = Date.now();
    noteSteerDelivered(map, now);
    noteTray(gatewayTrayFingerprint());

    const toRefresh: string[] = [];
    for (const [session, st] of map) {
      if (!st || !session) continue;
      const answeredAt = menuAnsweredAt(session, now);
      if (readBeforeAnswer(menuCache.get(session), answeredAt)) menuCache.delete(session);
      // Just answered: the screen may not have redrawn yet, so a read now still shows the answered prompt and would
      // be cached as the seat's menu (Claude gate on 6e107c4d). A new menu shows once the gateway's sweep flags it.
      if (answeredAt !== undefined && now - answeredAt < ANSWER_SETTLE_MS) continue;
      const prev = lastGatewayEvents.find((e) => e.seat === session);
      const statusChanged = !!prev && prev.status !== st.state;
      const flagged = !!(st.has_pending_menu || detectorNeedsYou(st.state));
      const cached = menuCache.get(session);
      const stale = !cached || now - cached.at >= MENU_TTL_MS;
      const hadMenu = !!(cached?.has || prev?.has_pending_menu);
      if (needsMenuRefresh({ flagged, statusChanged, hadMenu, stale })) toRefresh.push(session);
    }
    if (toRefresh.length) {
      const batch = toRefresh.slice(0, MENU_FETCH_CONCURRENCY);
      const menus = await fetchGatewayMenus(batch);
      for (const session of batch) {
        if (!menus.has(session)) continue;
        const menu = menus.get(session);
        const flagged = !!map.get(session)?.has_pending_menu;
        menuCache.set(session, menuRead(now, menu, flagged));
      }
    }

    const approvals = countPendingApprovalsByAgent(now);
    const inbox = countInboxByAgent();
    const questions = await countPendingQuestionsByAgent(now);

    const nextFp = new Map<string, string>();
    const events: LiveEvent[] = [];
    const poke: string[] = [];
    const nextStore = new Map<string, NeedsYouCounts>();
    for (const [session, st] of map) {
      if (!st || !session) continue;
      const prev = lastGatewayEvents.find((e) => e.seat === session);
      const ev = eventFromDetector(session, st);
      attachCachedMenu(ev, st, prev, menuCache.get(session), now);
      ev.waiting_for = waitingFor({ state: st.state, pending_menu: ev.pending_menu });
      const chip = (ev.id && gatewayChips.current().get(ev.id)) || gatewayChips.current().get(session);
      const left = chip?.context_left_pct;
      if (typeof left === 'number' && Number.isFinite(left) && left >= 0 && left < 100) {
        ev.context_left_pct = left;
      } else if (typeof prev?.context_left_pct === 'number') {
        ev.context_left_pct = prev.context_left_pct;
      }
      if (!ev.context_pct && prev?.context_pct) ev.context_pct = prev.context_pct;
      if (previewSource && ev.id) {
        // Keyed by the agent id, as GET /api/agents keys it (a row without one carries no preview, rather than a
        // different seat key's null). What the cache holds now; a seat whose status moved (a reply landed, a message
        // went in), that is working, or that moved in the last PREVIEW_SETTLE_MS, is re-read in the background and its
        // new line goes out on a later tick.
        const key = ev.id;
        ev.last_preview = previewSource.get(key);
        const pokedAt = previewPokedAt.get(key) ?? 0;
        const moved = !prev || prev.status !== st.state;
        if (moved) statusMovedAt.set(key, now);
        const settling = now - (statusMovedAt.get(key) ?? 0) < PREVIEW_SETTLE_MS;
        if (moved || ((st.state !== 'idle' || settling) && now - pokedAt >= PREVIEW_POKE_MS)) {
          poke.push(key);
          previewPokedAt.set(key, now);
        }
      }

      const ids = [ev.id, session].filter((x): x is string => !!x);
      const menusN = menuCountFor(ev, prev);
      const counts = buildNeedsYou({
        approvals: lookupCount(approvals, ...ids),
        menus: menusN,
        questions: lookupCount(questions, ...ids),
        inbox: lookupCount(inbox, ...ids),
        other: detectorNeedsYou(st.state) && menusN === 0 ? 1 : 0,
      });
      ev.needs_you = counts;
      for (const id of ids) nextStore.set(id, counts);

      events.push(ev);
      const fp = fingerprint(ev);
      nextFp.set(session, fp);
      if (lastGatewayFp.get(session) !== fp) sendStatus(ev);
    }
    for (const session of Array.from(lastGatewayFp.keys())) {
      if (!nextFp.has(session)) send(`event: gone\ndata: ${JSON.stringify({ seat: session })}\n\n`);
    }
    lastGatewayFp = nextFp;
    lastGatewayEvents = events;
    if (previewSource && poke.length) { try { void previewSource.refresh(poke); } catch { /* next tick */ } }
    replaceNeedsYou(nextStore);
    const alerts: StreamAlerts = {
      approvals_pending: sumCounts(approvals),
      questionnaires_pending: sumCounts(questions),
      inbox_total: sumCounts(inbox),
      needs_you_total: events.reduce((n, ev) => n + (ev.needs_you?.total || 0), 0),
    };
    const afp = JSON.stringify(alerts);
    if (afp !== lastAlertsFp) {
      lastAlerts = alerts;
      lastAlertsFp = afp;
      send(`event: alerts\ndata: ${afp}\n\n`);
    }
  } catch {
    gatewayOk = false;
  } finally {
    gatewayPolling = false;
  }
}


export interface StepLine { seat: string; text: string; ts: number | null }

export function readSteps(file = STEPS_FILE): Record<string, { text?: string; ts?: number }> {
  try {
    const raw = fs.readFileSync(file, 'utf-8');
    if (!raw.trim()) return {};
    const doc = JSON.parse(raw);
    const seats = doc && typeof doc === 'object' ? doc.seats : null;
    return seats && typeof seats === 'object' ? seats : {};
  } catch {
    return {};                                   // partial write / missing: skip this tick
  }
}

/** The step lines that changed since `last` (which it updates). Pure over its inputs, for the test. */
export function stepDeltas(seats: Record<string, { text?: string; ts?: number }>, last: Map<string, string>): StepLine[] {
  const out: StepLine[] = [];
  for (const [seat, info] of Object.entries(seats)) {
    const text = info && typeof info.text === 'string' ? info.text.slice(0, 160) : '';
    if (last.get(seat) === text) continue;
    last.set(seat, text);
    out.push({ seat, text, ts: typeof info?.ts === 'number' ? info.ts : null });
  }
  return out;
}

/** What a new page is handed: only lines with words that are still current. */
export function freshSteps(seats: Record<string, { text?: string; ts?: number }>, nowS: number): StepLine[] {
  return Object.entries(seats)
    .filter(([, i]) => i && typeof i.text === 'string' && i.text && typeof i.ts === 'number' && nowS - i.ts <= STEP_FRESH_S)
    .map(([seat, i]) => ({ seat, text: (i.text as string).slice(0, 160), ts: i.ts as number }));
}

function broadcastSteps(): void {
  for (const d of stepDeltas(readSteps(), lastStep)) send(`event: step\ndata: ${JSON.stringify(d)}\n\n`);
}

type SeatInfo = { status?: string; ts?: number; runtime?: string; session?: string };

function headlessFile(): string | null {
  if (process.env.HEADLESS_SEATS_FILE) return process.env.HEADLESS_SEATS_FILE;
  try {
    return path.join(dataDir(), 'state', 'headless-seats.json');
  } catch {
    return null;                                 // no config: nothing can be switched on
  }
}

/** The seats switched to headless (Claude only, as the Python reader). Missing or unreadable: none. */
export function headlessSeats(file: string | null = headlessFile()): Set<string> {
  const out = new Set<string>();
  if (!file) return out;
  try {
    const doc = JSON.parse(fs.readFileSync(file, 'utf-8'));
    const seats = doc && typeof doc === 'object' ? doc.seats : null;
    for (const [seat, e] of Object.entries(seats && typeof seats === 'object' ? seats : {})) {
      const entry = e as { headless?: unknown; runtime?: unknown };
      if (entry && entry.headless === true && String(entry.runtime || '').toLowerCase() === 'claude') out.add(seat);
    }
  } catch { /* default off */ }
  return out;
}

/** status.json's seats without the headless ones (by seat key or the row's session). Pure. */
export function withoutHeadless(seats: Record<string, SeatInfo>, headless: Set<string>): Record<string, SeatInfo> {
  if (!headless.size) return seats;
  const out: Record<string, SeatInfo> = {};
  for (const [seat, info] of Object.entries(seats)) {
    if (headless.has(seat) || (info && typeof info.session === 'string' && headless.has(info.session))) continue;
    out[seat] = info;
  }
  return out;
}

export function readSeats(file = STATUS_FILE, headless: Set<string> = headlessSeats()): Record<string, SeatInfo> {
  try {
    const raw = fs.readFileSync(file, 'utf-8');
    if (!raw.trim()) return {};
    const doc = JSON.parse(raw);
    const seats = doc && typeof doc === 'object' ? doc.seats : null;
    return seats && typeof seats === 'object' ? withoutHeadless(seats, headless) : {};
  } catch {
    // partial write / missing / malformed — skip this tick, keep last state
    return {};
  }
}

function send(payload: string): void {
  for (const client of clients) {
    try {
      client.write(payload);
    } catch {
      clients.delete(client);
      previewScope.delete(client);
    }
  }
}

function broadcastStatusDeltas(): void {
  if (gatewayOk) return; // gateway poller is the status source; telemetryd still feeds steps
  const seats = readSeats();
  const seen = new Set<string>();
  for (const [seat, info] of Object.entries(seats)) {
    const status = info && typeof info.status === 'string' ? info.status : '';
    if (!status) continue;
    seen.add(seat);
    if (lastStatus.get(seat) === status) continue; // no transition
    lastStatus.set(seat, status);
    const delta = { seat, status, ts: info.ts ?? null, runtime: info.runtime ?? null };
    send(`event: status\ndata: ${JSON.stringify(delta)}\n\n`);
  }
  // seats that disappeared from the file
  for (const seat of Array.from(lastStatus.keys())) {
    if (!seen.has(seat)) {
      lastStatus.delete(seat);
      send(`event: gone\ndata: ${JSON.stringify({ seat })}\n\n`);
    }
  }
}

export function initStatusStream(): void {
  // seed lastStatus WITHOUT broadcasting (avoids a burst on every new client/boot)
  for (const [seat, info] of Object.entries(readSeats())) {
    if (info && typeof info.status === 'string' && info.status) lastStatus.set(seat, info.status);
  }
  watcher = chokidar.watch(STATUS_FILE, {
    persistent: true,
    usePolling: false,
    ignoreInitial: true,
  });
  watcher.on('change', broadcastStatusDeltas);
  watcher.on('add', broadcastStatusDeltas);
  // steps: seeded the same way, then every change goes out
  stepDeltas(readSteps(), lastStep);
  stepWatcher = chokidar.watch(STEPS_FILE, { persistent: true, usePolling: false, ignoreInitial: true });
  stepWatcher.on('change', broadcastSteps);
  stepWatcher.on('add', broadcastSteps);
  if (!gatewayPollTimer) {
    void pollGatewayOnce();
    gatewayPollTimer = setInterval(() => { void pollGatewayOnce(); }, GATEWAY_POLL_MS);
    gatewayPollTimer.unref?.();
  }
}

/** Attach an SSE client and immediately hand it the current seats in small chunks (not one 82-seat frame). */
/** `canSee`: which seats' last_preview this client may read (server.ts passes the caller's agent scope). */
export function addStatusSSEClient(res: Response, canSee?: (id: string) => boolean): void {
  clients.add(res);
  if (canSee) previewScope.set(res, canSee);
  try {
    // The last poll's rows, with each seat's preview read fresh from the warm map: the poller pauses while no client is
    // connected, so after a gap those rows can predate the cache (every seat null, then filled ~1 s later).
    const snapshot: LiveEvent[] = lastGatewayEvents.length
      ? lastGatewayEvents.map((ev) => (previewSource && ev.id ? { ...ev, last_preview: previewSource.get(ev.id) } : ev))
      : Object.entries(readSeats())
        .filter(([, i]) => i && typeof i.status === 'string' && i.status)
        .map(([seat, i]) => ({ seat, status: i.status as string, ts: i.ts ?? null, runtime: i.runtime ?? null }));
    writeSnapshotChunks(res, snapshot);
    if (lastAlerts) writeFlushed(res, `event: alerts\ndata: ${JSON.stringify(lastAlerts)}\n\n`);
    for (const d of freshSteps(readSteps(), Date.now() / 1000)) writeFlushed(res, `event: step\ndata: ${JSON.stringify(d)}\n\n`);
    if (lastTray) writeFlushed(res, trayFrame(lastTray));
  } catch {
    /* snapshot best-effort */
  }
  // Cold start: no cached gateway map yet — kick a poll so seats start arriving as status events.
  if (!lastGatewayEvents.length) void pollGatewayOnce();
  res.on('close', () => {
    clients.delete(res);
    previewScope.delete(res);
  });
}

export function getStatusSSEClientCount(): number {
  return clients.size;
}

export function stopStatusStream(): void {
  if (watcher) {
    watcher.close();
    watcher = null;
  }
  if (stepWatcher) {
    void stepWatcher.close();
    stepWatcher = null;
  }
  if (gatewayPollTimer) {
    clearInterval(gatewayPollTimer);
    gatewayPollTimer = null;
  }
}

export interface SettingChangeEvent { key: string; value: unknown; changedBy: string; changedAt: string }

/** Settings: an Everyone change, so every other open dashboard shows it without a reload. */
export function broadcastSetting(change: SettingChangeEvent): void {
  send(`event: setting\ndata: ${JSON.stringify(change)}\n\n`);
}

export interface SendEvent { seat: string; client_send_id: string; state: string; ts: string;
  /** A send-now pressed while the send was being typed (routes/agent-send.ts): what it did once it fired. */
  send_now?: string;
  /** A queued (delivered-steer) send went into the agent: its id and when (ISO). The Queued chip under it goes. */
  message_id?: string; delivered_at?: string }

type SteerListener = (session: string, messageId: string, at: number) => void;
const steerListeners: SteerListener[] = [];
/** Queued messages already handed on, so each goes out once (message_id -> when it was seen, ms). */
const steerSeen = new Map<string, number>();
const STEER_SEEN_KEEP_MS = 10 * 60 * 1000;

/** Called once per queued message the gateway reports gone (its /agents steer_delivered), from the stream's poll. */
export function onSteerDelivered(fn: SteerListener): void { steerListeners.push(fn); }

/** Hands each new steer_delivered entry in this poll to the listeners (exported for tests). */
export function noteSteerDelivered(map: Map<string, DetectorStatus>, now: number = Date.now()): void {
  for (const [id, at] of steerSeen) if (now - at > STEER_SEEN_KEEP_MS) steerSeen.delete(id);
  for (const [session, st] of map) {
    for (const d of st?.steer_delivered ?? []) {
      if (steerSeen.has(d.message_id)) continue;
      steerSeen.set(d.message_id, now);
      for (const fn of steerListeners) {
        try { fn(session, d.message_id, d.at); } catch { /* one listener never stops the others or the poll */ }
      }
    }
  }
}

/** A named send's outcome (lib/send-ledger.ts): the chat's Queued bubble resolves from this, never from a timeout.
 *  The words never ride the stream; a client fetches GET /api/agents/:id/send/:client_send_id for the full answer. */
export function broadcastSend(ev: SendEvent): void {
  send(`event: send\ndata: ${JSON.stringify(ev)}\n\n`);
}

// ── The Now tray (contract now-tray addendum: push, never a poll) ──────────────────────────────────────────────────
// The gateway keeps the fleet-wide fingerprint and carries it on GET /agents, which this stream already polls each
// second (the steer "delivered" precedent). A change of top_id, count or card_fold goes out once as `event: tray`; a
// client then refetches GET /api/away/tray for its own scope.

/** top_id|count|card_fold of the fingerprint last broadcast (null before the first), and that fingerprint (a new
 *  client's). */
let lastTrayKey: string | null = null;
let lastTray: TrayFingerprint | null = null;

function trayFrame(fp: TrayFingerprint): string {
  const ev = { version: fp.version, top_id: fp.top_id, count: fp.count, card_fold: fp.card_fold ?? 0,
    changed_at: fp.changed_at };
  return `event: tray\ndata: ${JSON.stringify(ev)}\n\n`;
}

/** One `event: tray` frame to every client. */
export function broadcastTray(fp: TrayFingerprint): void {
  send(trayFrame(fp));
}

/** Broadcasts the fingerprint when its top, count or card fold differs from the last one sent; true when it did
 *  (exported for tests). A missing fingerprint (an older gateway, no tray built yet) sends nothing and forgets
 *  nothing. */
export function noteTray(fp: TrayFingerprint | null): boolean {
  if (!fp) return false;
  const key = `${fp.top_id ?? ''}|${fp.count}|${fp.card_fold ?? 0}`;
  if (key === lastTrayKey) return false;
  lastTrayKey = key;
  lastTray = fp;
  broadcastTray(fp);
  return true;
}
