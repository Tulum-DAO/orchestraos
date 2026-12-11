/**
 * queued-merge — msg_store merge for queued-native-render (P1, DEC-1789392107605493,
 * CONSENSUS_REACHED @5b530acf). Owner: orchestraos-queue-render-dev.
 *
 * Merges two classes of msg_store rows into the transcript items[] so queued
 * phone/watch messages stop "disappearing":
 *
 *   B1 (native queued user turns): still-pending held_message rows (deliver_raw
 *       phone/watch lane) -> synthetic {kind:text, role:user, queued:true}.
 *       DEDUP is keyed ONLY on the row's own authoritative delivered_at: a row
 *       whose delivered_at is set has already been injected as a raw-body JSONL
 *       user turn, so its synthetic is dropped (no body-match heuristic — that
 *       would silently drop a legitimately-distinct message, violating D2/W1).
 *       Residual: delivered_at stamps at inject slightly before the JSONL flush,
 *       so a resolving message can blink out for ~one poll then reappear as the
 *       real turn — brief, self-healing, never data loss.
 *
 *   B2 (processed-batch div): acknowledged self-bound rows carrying a write-once
 *       metadata.batch_id (stamped by the Stop-hook drain) -> ONE queued_batch
 *       node per batch, entries NEWEST->OLDEST.
 *
 *   B3 (live card): a self-bound row with NO batch_id yet, which the transcript proves was
 *       injected (exactly one queued item whose text EQUALS the row's body, and no other row
 *       with that body) -> a one-entry
 *       queued_batch at once, at the injected item's position. The batch id is stamped by
 *       the Stop drain, i.e. at the END of the agent's turn: without B3 the operator saw the
 *       raw bubble for the whole turn and the card only after it (and never, for a row the
 *       agent acked before its drain ran). Once the drain stamps it, B2 takes the row over:
 *       card -> card, never card -> bubble -> card, under the SAME key (msg:<oldest row id>).
 *
 * READ-ONLY, and its own connection (not the write-handle singleton): opens a
 * readonly better-sqlite3 handle on MSG_DB_PATH || <ORCHESTRA>/state/tasks.db.
 * WAL allows concurrent readers; a reader never blocks the writer. Every DB
 * access is best-effort (fail-open to the un-merged items) — a transcript must
 * never fail because the queue read hiccuped.
 *
 * IMPORTANT (SSE-safety, §3e/A1): this merge is called ONLY from the poll route
 * (normalizeTranscript(..., includeQueued=true)); the SSE tailer never enables
 * it, so its ephemeral B1 synthetics never enter the monotonic-append delta.
 */
import { boundQueuedBatches, earliestTurnMs } from './queued-bound.js';
import Database, { type Database as DB } from 'better-sqlite3';
import { join } from 'path';
import { loadConfig } from '../lib/config.js';
import { hasReactionWake } from '../lib/reaction-wake-text.js';
import type { RelayRow } from '../lib/audience.js';

const ORCHESTRA = process.env.ORCHESTRA_DIR || loadConfig().dataDir;

let cached: { path: string; db: DB } | null = null;

function dbPath(): string {
  return process.env.MSG_DB_PATH || join(ORCHESTRA, 'state', 'tasks.db');
}

// Lazy, cached, READONLY connection. Re-opens if MSG_DB_PATH changed (tests).
function conn(): DB | null {
  const path = dbPath();
  if (cached && cached.path === path) return cached.db;
  try {
    if (cached) { try { cached.db.close(); } catch { /* ignore */ } }
    const db = new Database(path, { readonly: true, fileMustExist: true });
    db.pragma('busy_timeout = 2000');
    cached = { path, db };
    return db;
  } catch {
    cached = null;
    return null;
  }
}

/** One message by id, for the chat to tell what a relay's router line carries (lib/audience.ts relayAsk,
 *  mailCarriesPersonWords: the line has only a clipped subject). Read-only, best-effort: null when the store or the row cannot be read. Rows never change,
 *  so a hit is memoised (bounded). */
const relayRows = new Map<string, RelayRow>();
const RELAY_MEMO_MAX = 256;
export function readRelayMessage(id: string): RelayRow | null {
  if (!/^[A-Za-z0-9_]{1,80}$/.test(id)) return null;
  const hit = relayRows.get(id);
  if (hit) return hit;
  const db = conn();
  if (!db) return null;
  try {
    const row = db.prepare(`SELECT from_agent, subject, body, type, parent_id, metadata FROM messages WHERE id = ?`).get(id) as any;
    if (!row) return null;
    let metadata: Record<string, unknown> = {};
    try { const m = JSON.parse(String(row.metadata ?? '')); if (m && typeof m === 'object') metadata = m; } catch { /* none */ }
    const msg: RelayRow = { from_agent: String(row.from_agent ?? ''), subject: String(row.subject ?? ''), body: String(row.body ?? ''),
      type: String(row.type ?? ''), parent_id: row.parent_id ? String(row.parent_id) : null, metadata };
    if (relayRows.size >= RELAY_MEMO_MAX) relayRows.delete(relayRows.keys().next().value as string);
    relayRows.set(id, msg);
    return msg;
  } catch { return null; }
}

interface BatchEntry { agent: string; sent_ts: string; body: string }

// B1: still-pending held phone/watch messages for this agent.
function b1QueuedTurns(db: DB, agentId: string): any[] {
  try {
    const rows = db.prepare(
      `SELECT id, from_agent, body, created_at FROM messages
        WHERE to_agent = ? AND type = 'held_message'
          AND delivered_at IS NULL
          AND status IN ('pending', 'processing')
        ORDER BY created_at ASC`).all(agentId) as any[];
    // A reaction wake is the agent's to read, never a bubble (lib/reaction-wake-text.ts).
    return rows.filter((r) => !hasReactionWake(String(r.body ?? ''))).map((r) => ({
      kind: 'text',
      role: 'user',
      text: String(r.body ?? ''),
      ts: r.created_at,
      uuid: `queued:${r.id}`,
      queued: true,
    }));
  } catch {
    return [];
  }
}

// B2: acknowledged self-bound rows grouped by write-once metadata.batch_id. `claimed` receives the
// id of every row B2 renders, so B3 can take exactly the rest.
function b2Batches(db: DB, agentId: string, claimed: Set<string> = new Set()): any[] {
  try {
    const rows = db.prepare(
      `SELECT id, from_agent, body, created_at, metadata, acknowledged_at FROM messages
        WHERE to_agent = ? AND metadata LIKE '%"batch_id"%'
          AND (acknowledged_at IS NOT NULL OR status IN ('acknowledged', 'archived'))
        ORDER BY created_at DESC`).all(agentId) as any[];
    const batches = new Map<string, { entries: BatchEntry[]; ts: string; first: string }>();
    for (const r of rows) {
      let md: any = {};
      try { md = r.metadata ? JSON.parse(r.metadata) : {}; } catch { md = {}; }
      const bid = md && typeof md.batch_id === 'string' ? md.batch_id : null;
      if (!bid) continue;
      claimed.add(String(r.id));
      const b = batches.get(bid) || { entries: [], ts: '', first: '' };
      b.first = String(r.id);             // rows arrive newest->oldest: the last one seen is the oldest
      // rows arrive newest->oldest (created_at DESC) -> entries stay newest-first
      b.entries.push({ agent: String(r.from_agent ?? ''), sent_ts: String(r.created_at ?? ''), body: String(r.body ?? '') });
      const cand = String(r.acknowledged_at || md.processed_ts || r.created_at || '');
      if (!b.ts || cand > b.ts) b.ts = cand;
      batches.set(bid, b);
    }
    const out: any[] = [];
    for (const [bid, b] of batches) {
      // Keyed by the batch's OLDEST message, the key that message's live card (B3) already had: the
      // card keeps ONE identity when the drain batches it, so clients that key per-card state on it
      // (iOS keeps expansion in a Set by row id) update it in place instead of deleting and
      // re-inserting it. A batch's membership is write-once, so the oldest row never changes.
      out.push({ kind: 'queued_batch', count: b.entries.length, entries: b.entries, ts: b.ts, key: `msg:${b.first}` });
    }
    return out;
  } catch {
    return [];
  }
}

// B3: a body shorter than this is not distinctive enough to attribute (the same floor
// dropQueuedCommandsCoveredByBatches uses, so B3 never renders a card the drop would then fail
// to pair with its bubble).
const LIVE_MIN = 40;

/** The B3 cards, by identity: bound by exact text, so they cover only that text (see
 *  dropQueuedCommandsCoveredByBatches). Not a field: it never reaches a client. */
export const LIVE_CARDS = new WeakSet<object>();
/** A live card's anchor: the logged queued item it was bound to. The card is drawn where that
 *  message entered the log. Not a field: it never reaches a client. */
export const LIVE_ANCHOR = new WeakMap<object, object>();
const LIVE_LIMIT = 200;

const norm = (s: unknown) => String(s ?? '').replace(/\s+/g, ' ').trim();

// B3: self-bound rows not yet batched, rendered as a card the moment the log shows them injected.
// Bound by EXACT body equality (measured: the logged queued_command prompt IS the row body), and
// only when the match is unique on BOTH sides. Two rows with one body (a re-send of the same
// answer) or one body typed twice is AMBIGUOUS: no live card, and the drain's batch (B2) shows it
// at the end of the turn as before. A late card is a timing annoyance; a card naming the wrong
// sender, or two rows folded into one, is wrong data the operator cannot detect.
function b3LiveCards(db: DB, agentId: string, items: any[], floorMs: number | null, claimed: Set<string>): any[] {
  // No real turn in the window = nothing to anchor the search to: the unbounded scan cost 128 ms per
  // poll on a busy seat (#327 review). Such a window has no mid-turn message to card anyway.
  if (floorMs === null) return [];
  const queuedByText = new Map<string, any[]>();
  for (const it of items) {
    if (it?.kind !== 'text' || !it.queued) continue;
    const t = norm(it.text);
    if (t.length < LIVE_MIN) continue;
    queuedByText.set(t, [...(queuedByText.get(t) || []), it]);
  }
  if (!queuedByText.size) return [];
  try {
    const floorIso = new Date(floorMs - 60_000).toISOString();
    // Every row B2 did NOT render, batch_id or not: the drain stamps batch_id BEFORE the row is acked,
    // so "no batch_id" would leave a stamped-but-unacked row in neither lane (a bubble again).
    const rows = db.prepare(
      `SELECT id, from_agent, body, created_at FROM messages
        WHERE to_agent = ? AND type != 'held_message'
          AND created_at >= ?
        ORDER BY created_at DESC LIMIT ${LIVE_LIMIT}`).all(agentId, floorIso) as any[];
    const rowsByBody = new Map<string, any[]>();
    for (const r of rows) {
      if (claimed.has(String(r.id))) continue;
      const b = norm(r.body);
      if (b.length < LIVE_MIN || !queuedByText.has(b)) continue;   // not injected yet: no card
      rowsByBody.set(b, [...(rowsByBody.get(b) || []), r]);
    }
    const out: any[] = [];
    for (const [b, rs] of rowsByBody) {
      const qs = queuedByText.get(b) || [];
      if (rs.length !== 1 || qs.length !== 1) continue;          // ambiguous: leave it to the drain
      const r = rs[0];
      const card = { kind: 'queued_batch', count: 1,
        entries: [{ agent: String(r.from_agent ?? ''), sent_ts: String(r.created_at ?? ''), body: String(r.body ?? '') }],
        ts: qs[0].ts ?? r.created_at, key: `msg:${r.id}` };
      LIVE_CARDS.add(card);
      LIVE_ANCHOR.set(card, qs[0]);
      out.push(card);
    }
    return out;
  } catch {
    return [];
  }
}

const ANCHOR_MIN = 40; // the same distinctiveness floor dropQueuedCommandsCoveredByBatches uses

/** Does this processed batch cover the logged queued item (the same rule the route's drop uses)? */
function batchCovers(batch: any, it: any): boolean {
  if (it?.kind !== 'text' || !it.queued) return false;
  const t = String(it.text || '').trim();
  if (t.length < ANCHOR_MIN) return false;
  const head = t.slice(0, ANCHOR_MIN);
  return (batch.entries || []).some((e: any) => {
    const b = String(e?.body || '').trim();
    return b && (b.includes(head) || t.includes(b.slice(0, ANCHOR_MIN)));
  });
}

/**
 * Place the synthetics at their DELIVERY position; the log's own items never move.
 *
 * The log is in delivery order: a message sits where the agent took it in. Sorting the merged
 * list by `ts` (what this did before) reordered the LOG itself whenever any synthetic was
 * present: a message typed a second before a reply landed, but taken in after it, was drawn
 * ABOVE that reply (the operator's report, 2026-10-22).
 * - a live card (B3) goes where its message entered the log (the bubble it replaces);
 * - a processed batch (B2) goes where the log shows one of its messages, else by its time
 *   BETWEEN log items (inserted, never sorting them);
 * - a still-pending message (B1) has not been delivered, so it goes after everything.
 */
export function placeByDelivery(items: any[], pending: any[], batches: any[], live: any[]): any[] {
  const before = new Map<number, any[]>();      // log index -> synthetics drawn just before it
  const tail: any[] = [];
  const put = (i: number, node: any) => {
    if (i < 0 || i >= items.length) { tail.push(node); return; }
    before.set(i, [...(before.get(i) || []), node]);
  };
  // Carry-forward time of each log item, for the batches the log does not show.
  const times: number[] = [];
  let last = Number.NEGATIVE_INFINITY;
  for (const it of items) {
    const n = Date.parse(String(it?.ts ?? ''));
    if (!Number.isNaN(n)) last = n;
    times.push(last);
  }
  // Each logged message anchors at most ONE card: two batches sharing an opening must not both
  // claim the first message that matches.
  const used = new Set<number>();
  for (const card of live) {
    const anchor = LIVE_ANCHOR.get(card);
    const at = anchor ? items.indexOf(anchor) : -1;
    if (at >= 0) used.add(at);
    put(at, card);
  }
  const byTime = [...batches].sort((x, y) => (Date.parse(String(x.ts)) || 0) - (Date.parse(String(y.ts)) || 0));
  for (const batch of byTime) {
    const at = items.findIndex((it, i) => !used.has(i) && batchCovers(batch, it));
    if (at >= 0) { used.add(at); put(at, batch); continue; }
    const t = Date.parse(String(batch.ts ?? ''));
    put(Number.isNaN(t) ? -1 : times.findIndex((x) => x > t), batch);
  }
  const out: any[] = [];
  items.forEach((it, i) => { out.push(...(before.get(i) || []), it); });
  return [...out, ...tail, ...pending];
}

/**
 * Return a NEW array = items + synthetic B1/B2/B3 nodes at their delivery positions (the log's
 * own order is kept; see placeByDelivery). Fail-open: on any error, returns the items unchanged.
 */

/** A cheap signature of this agent's rows in the store, for the first-page cache
 *  (services/transcript-first-page-cache.ts): per status, how many rows address the agent and the
 *  newest of them, so a row moving between statuses (pending -> delivered -> acknowledged: the held
 *  turns B1 shows leave the page, B2 admits an acknowledged one) changes the string. One query,
 *  covered by idx_messages_inbox (to_agent, status, created_at); 3.9 ms on a 17,195-row inbox. The
 *  merge itself (B2's LIKE over every row) is what the cache saves. '' with no store. */
export function queuedStateSig(agentId: string): string {
  const db = conn();
  if (!db) return '';
  try {
    let st = sigStatements.get(db);
    if (!st) {
      // ONE query, served from idx_messages_inbox (to_agent, status, created_at) as a COVERING index: per status, how many
      // rows and the newest rowid. Any status move (pending -> processing -> delivered -> acknowledged / archived) and any
      // new row changes it, so B2's admission at the ack (delivered -> acknowledged) is a new state. Measured on the live
      // store, busiest agent (17,195 rows): 3.9 ms; the earlier count(acknowledged_at) shape left the covering index and
      // read every row's overflow pages: 61 ms (delta review of #660).
      st = db.prepare(`SELECT status, count(*) AS n, max(rowid) AS r FROM messages WHERE to_agent = ? GROUP BY status ORDER BY status`);
      sigStatements.set(db, st);
    }
    const rows = st.all(agentId) as { status: string; n: number; r: number | null }[];
    return rows.length ? rows.map((x) => `${x.status}=${x.n}:${x.r ?? ''}`).join(',') : 'none';
  } catch {
    return '';
  }
}
const sigStatements = new WeakMap<DB, ReturnType<DB['prepare']>>();

/** The B1 and B2 rows of one agent, as read under one state signature (queuedStateSig). B2's query is a LIKE over every
 *  row addressed to the agent (17,000 rows, a 250 MB store: 0.2-1 s per read on a loaded box), and it ran on EVERY page
 *  build, which is what made a first-page miss cost seconds whatever the log's size. The rows change only when the
 *  store's state for the agent does, and the signature says when: the first-page cache already trusts it for the whole
 *  page. B3 is not kept: it depends on the window's own items and its query is bounded (LIVE_LIMIT). */
interface QueuedRows { sig: string; pending: any[]; batches: any[]; claimed: Set<string> }
/** Agents whose rows are kept (least recently built first): B2's rows are an agent's whole batch history, so the memo is
 *  bounded by agents, not left to grow with every seat ever viewed. */
export const QUEUED_MEMO_MAX_AGENTS = 64;
const queuedRows = new Map<string, QueuedRows>();
let reads = 0;

/** How many times the B1/B2 rows were read from the store (tests: a second build under the same state reads nothing). */
export function queuedMergeReads(): number { return reads; }
export function queuedMemoSize(): number { return queuedRows.size; }
export function clearQueuedMergeCache(): void { queuedRows.clear(); }

function rowsFor(db: DB, agentId: string): QueuedRows {
  const sig = queuedStateSig(agentId);
  const kept = sig ? queuedRows.get(agentId) : undefined;
  if (kept && kept.sig === sig) {
    queuedRows.delete(agentId);
    queuedRows.set(agentId, kept);          // most recently built last
    return kept;
  }
  // One read snapshot for both lanes: a batch stamp or an ack landing between the two queries
  // must not drop a row out of both B2 and B3 for a poll (B3 reads `claimed` from this snapshot).
  let pending: any[] = [], batches: any[] = [];
  const claimed = new Set<string>();
  db.transaction(() => {
    pending = b1QueuedTurns(db, agentId);
    batches = b2Batches(db, agentId, claimed);
  })();
  reads += 1;
  const fresh = { sig, pending, batches, claimed };
  if (sig) {
    queuedRows.delete(agentId);
    queuedRows.set(agentId, fresh);
    while (queuedRows.size > QUEUED_MEMO_MAX_AGENTS) queuedRows.delete(queuedRows.keys().next().value as string);
  }
  return fresh;
}

export function mergeQueuedItems(items: any[], agentId: string): any[] {
  if (!agentId) return items;
  const db = conn();
  if (!db) return items;
  // B1 (still-pending held turns) is CURRENT STATE and is never bounded: it is the only thing
  // on screen for an agent that has not started a turn yet, and dropping it would hide a
  // message the operator just sent. Only B2, which is history, is bounded.
  const floor = earliestTurnMs(items);
  let pending: any[] = [], batches: any[] = [], live: any[] = [];
  try {
    const rows = rowsFor(db, agentId);
    // Copies: the kept rows are tagged in place later (lib/audience.ts tagSynthetics stamps audience/exchange only when
    // audience is undefined), so a shared object would carry the FIRST window's tags into every later build.
    pending = rows.pending.map((r) => ({ ...r }));
    // bound first (it returns the same objects), then copy only what is kept
    batches = boundQueuedBatches(rows.batches, floor)
      .map((b) => ({ ...b, entries: Array.isArray(b.entries) ? b.entries.map((e: any) => ({ ...e })) : b.entries }));
    // B3 needs the transcript's own evidence of injection, so it can never show a row early.
    live = b3LiveCards(db, agentId, items, floor, rows.claimed);
  } catch {
    return items;
  }
  if (!pending.length && !batches.length && !live.length) return items;
  return placeByDelivery(items, pending, batches, live);
}
