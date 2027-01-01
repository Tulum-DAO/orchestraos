/**
 * Cards created this turn (card chip part 2, gm spec msg_ac4e71fd item 3): a card or questionnaire the seat
 * POSTED during a turn rides on that turn's closing reply as `cards` (full ids, oldest first), so the chat can
 * show it answerable under the reply even when the words never name it. Only that turn's cards: never the
 * seat's backlog (Shaw, 12-31: "ONLY the card the agent is speaking about or mentioning").
 *
 * A turn starts at a user text line that is not a mid-turn or queued line, and runs to the next one. Its
 * closing reply is its last assistant text. A card belongs to the turn when its author is the seat (its
 * -g<N> / -gen<N> generations included) and it was created between the turn's first line and its closing reply. Ids the reply
 * already names are left out (the text renders those): a full id, or its short form apr_<8 hex> (web and iOS draw a short
 * id as the card's chip too, so a second chip under the reply would be a double). At most MAX_TURN_CARDS per reply.
 *
 * SECOND SOURCE (card guard v2, services/card-attach.ts): the card a reply is ABOUT, decided once per closing reply of
 * an operator-opened turn and stored in <data>/state/card-attach.db (lib/cardAttachStore.ts). `attachedFor` reads it by
 * the uuid of every assistant text of the turn, so a decided card rides on the turn's closing reply even when a later
 * reply closed it. Created cards first (oldest first), then the attached one; no id twice, the cap covers both.
 * Fail-open: any trouble leaves the items as they were.
 */
import Database from 'better-sqlite3';
import { existsSync } from 'fs';
import { join } from 'path';
import type { AttachedFor } from './cardAttachStore.js';
import { canonAuthor, namedIds, namesCard } from './cardAttach.js';

export const MAX_TURN_CARDS = 5;
const CLOSING_SLACK_MS = 2000;

/** (agentId, fromMs, toMs) -> the seat's cards created in [fromMs, toMs) with their creation time, any order.
 *  Called ONCE per window (the whole window's range); stampCards buckets the rows per turn. */
export type CardsFor = (agentId: string, fromMs: number, toMs: number) => { id: string; ms: number }[];

export { canonAuthor };

function tsMs(ts: unknown): number | null {
  if (typeof ts !== 'string' || !ts) return null;
  const ms = Date.parse(ts);
  return Number.isFinite(ms) ? ms : null;
}

/** The server's own opener rule (chat-transcript isOpenerItem): a line the seat did not type into a running turn. */
function opensTurn(it: any): boolean {
  return it?.kind === 'text' && it.role === 'user' && !it.mid_turn && !it.continues_turn && !it.queued && !it.is_system;
}

export function stampCards(items: any[], agentId: string, cardsFor: CardsFor, attachedFor?: AttachedFor): any[] {
  try {
    const starts: number[] = [];
    items.forEach((it, i) => { if (opensTurn(it)) starts.push(i); });
    if (!starts.length) return items;
    // Each turn: [its first line, its closing reply + slack), cut at the next turn's first line.
    const turns: { start: number; closing: number; from: number; to: number }[] = [];
    starts.forEach((s, k) => {
      const end = k + 1 < starts.length ? starts[k + 1] : items.length;
      const from = tsMs(items[s]?.ts);
      if (from === null) return;
      let closing = -1;
      for (let i = end - 1; i > s; i--) {
        const it = items[i];
        if (it?.kind === 'text' && it.role === 'assistant' && String(it.text || '').trim()) { closing = i; break; }
      }
      if (closing < 0) return;
      // A card is posted by a tool call BEFORE the closing reply is written: the range ends at that reply (plus
      // a little clock slack), never later, so a page's last turn does not swallow what came after it.
      const closingMs = tsMs(items[closing]?.ts);
      const nextMs = k + 1 < starts.length ? tsMs(items[end]?.ts) : null;
      const to = Math.min(closingMs === null ? Number.POSITIVE_INFINITY : closingMs + CLOSING_SLACK_MS,
                          nextMs === null ? Number.POSITIVE_INFINITY : nextMs);
      if (Number.isFinite(to)) turns.push({ start: s, closing, from, to });
    });
    if (!turns.length) return items;
    let rows: { id: string; ms: number }[] = [];
    try {
      rows = cardsFor(agentId, Math.min(...turns.map((t) => t.from)), Math.max(...turns.map((t) => t.to)));
    } catch { rows = []; }
    // The second source: every assistant text of each turn, by uuid (the decision names the reply it was made for).
    const replyUuids = (t: { start: number; closing: number }): string[] => {
      const out: string[] = [];
      for (let i = t.start + 1; i <= t.closing; i++) {
        const it = items[i];
        if (it?.kind === 'text' && it.role === 'assistant' && typeof it.uuid === 'string' && it.uuid) out.push(it.uuid);
      }
      return out;
    };
    let attached = new Map<string, string>();
    if (attachedFor) {
      try { attached = attachedFor(turns.flatMap(replyUuids)); } catch { attached = new Map(); }
    }
    if (!rows.length && !attached.size) return items;
    const out = items.slice();
    for (const t of turns) {
      const named = namedIds(String(items[t.closing].text || ''));
      const created = rows.filter((r) => r.ms >= t.from && r.ms < t.to).sort((a, b) => a.ms - b.ms).map((r) => r.id);
      // one attached card per turn at most: the latest decided reply's (review r1 M3)
      const about = replyUuids(t).map((u) => attached.get(u)).filter((x): x is string => !!x).slice(-1);
      const cards: string[] = [];
      for (const id of [...created, ...about]) {
        if (cards.length >= MAX_TURN_CARDS) break;
        if (!cards.includes(id) && !namesCard(id, named)) cards.push(id);
      }
      if (cards.length) out[t.closing] = { ...items[t.closing], cards };
    }
    return out;
  } catch {
    return items;
  }
}

/** When a card was first asked: a repush rewrites created_at to now, so a repushed backlog card keeps its first
 *  time (evidence.repush.first_created_at) and never shows as "created this turn". */
function firstCreated(createdAt: string, evidence: unknown): number | null {
  try {
    const ev = typeof evidence === 'string' && evidence ? JSON.parse(evidence) : null;
    const first = ev && typeof ev === 'object' && ev.repush && typeof ev.repush === 'object' ? ev.repush.first_created_at : null;
    if (typeof first === 'string' && first) return tsMs(first);
  } catch { /* not JSON: the row's own time */ }
  return tsMs(createdAt);
}

/** The live reader: the approvals store's cards and questionnaires, read-only. The store is opened per call (one
 *  call per window), so a store created or recovered after the API started is read as it is now. The path is the
 *  approvals store's own (APPROVAL_DB_PATH, else <data>/state/tasks.db). */
export function defaultCardsFor(dataDir: string): CardsFor {
  return (agentId, fromMs, toMs) => {
    const path = process.env.APPROVAL_DB_PATH || join(dataDir, 'state', 'tasks.db');
    if (!existsSync(path)) return [];
    let db: Database.Database | null = null;
    try {
      db = new Database(path, { readonly: true, fileMustExist: true });
      // A coarse string bound first (stored stamps are ISO, some with microseconds and +00:00), exact below.
      const since = new Date(fromMs - 2000).toISOString().slice(0, 19);
      const me = canonAuthor(agentId);
      const out: { id: string; ms: number }[] = [];
      for (const [table, ev] of [['approval_requests', 'evidence'], ['questionnaires', 'NULL']]) {
        let rows: any[] = [];
        try {
          rows = db.prepare(`SELECT id, from_agent, created_at, ${ev} AS evidence FROM ${table} WHERE created_at >= ?`)
            .all(since) as any[];
        } catch { /* the table (or column) is absent on this install */ }
        for (const r of rows) {
          if (canonAuthor(r.from_agent) !== me) continue;
          const ms = firstCreated(r.created_at, r.evidence);
          if (ms !== null && ms >= fromMs && ms < toMs) out.push({ id: r.id, ms });
        }
      }
      return out;
    } catch {
      return [];
    } finally {
      try { db?.close(); } catch { /* closed */ }
    }
  };
}
