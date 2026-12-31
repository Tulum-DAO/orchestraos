/**
 * Cards created this turn (card chip part 2, gm spec msg_ac4e71fd item 3): a card or questionnaire the seat
 * POSTED during a turn rides on that turn's closing reply as `cards` (full ids, oldest first), so the chat can
 * show it answerable under the reply even when the words never name it. Only that turn's cards: never the
 * seat's backlog (Shaw, 12-31: "ONLY the card the agent is speaking about or mentioning").
 *
 * A turn starts at a user text line that is not a mid-turn or queued line, and runs to the next one. Its
 * closing reply is its last assistant text. A card belongs to the turn when its author is the seat (its
 * -g<N> / -gen<N> generations included) and it was created between the turn's first line and its closing reply. Ids the reply
 * already names are left out (the text renders those). At most MAX_TURN_CARDS per reply.
 * Fail-open: any trouble leaves the items as they were.
 */
import Database from 'better-sqlite3';
import { existsSync } from 'fs';
import { join } from 'path';

export const MAX_TURN_CARDS = 5;
const CLOSING_SLACK_MS = 2000;
const FULL_ID = /\b(?:apr|qnr)_[0-9a-f]{8}_\d{1,8}\b/g;

/** (agentId, fromMs, toMs) -> ids the seat created in [fromMs, toMs), oldest first. */
export type CardsFor = (agentId: string, fromMs: number, toMs: number) => string[];

export function canonAuthor(name: string): string {
  return String(name || '').replace(/-(?:gen|g)\d+$/, '');
}

function tsMs(ts: unknown): number | null {
  if (typeof ts !== 'string' || !ts) return null;
  const ms = Date.parse(ts);
  return Number.isFinite(ms) ? ms : null;
}

function opensTurn(it: any): boolean {
  return it?.kind === 'text' && it.role === 'user' && !it.mid_turn && !it.continues_turn && !it.queued;
}

export function stampCards(items: any[], agentId: string, cardsFor: CardsFor): any[] {
  try {
    const starts: number[] = [];
    items.forEach((it, i) => { if (opensTurn(it)) starts.push(i); });
    if (!starts.length) return items;
    const out = items.slice();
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
      if (!Number.isFinite(to)) return;
      let ids: string[];
      try { ids = cardsFor(agentId, from, to); } catch { return; }
      const named = new Set(String(items[closing].text || '').match(FULL_ID) || []);
      const cards = ids.filter((id) => !named.has(id)).slice(0, MAX_TURN_CARDS);
      if (cards.length) out[closing] = { ...items[closing], cards };
    });
    return out;
  } catch {
    return items;
  }
}

/** The live reader: the approvals store's cards and questionnaires, read-only, one handle per data dir. */
export function defaultCardsFor(dataDir: string): CardsFor {
  let db: Database.Database | null = null;
  let tried = false;
  return (agentId, fromMs, toMs) => {
    if (!tried) {
      tried = true;
      const path = join(dataDir, 'state', 'tasks.db');
      if (existsSync(path)) {
        try { db = new Database(path, { readonly: true, fileMustExist: true }); } catch { db = null; }
      }
    }
    if (!db) return [];
    // A coarse string bound first (stored stamps are ISO, some with microseconds and +00:00), exact below.
    const since = new Date(fromMs - 2000).toISOString().slice(0, 19);
    const me = canonAuthor(agentId);
    const rows: { id: string; from_agent: string; created_at: string }[] = [];
    for (const table of ['approval_requests', 'questionnaires']) {
      try {
        rows.push(...(db.prepare(`SELECT id, from_agent, created_at FROM ${table} WHERE created_at >= ? LIMIT 200`)
          .all(since) as any[]));
      } catch { /* the table is absent on this install */ }
    }
    return rows
      .map((r) => ({ id: r.id, ms: tsMs(r.created_at), mine: canonAuthor(r.from_agent) === me }))
      .filter((r) => r.mine && r.ms !== null && r.ms >= fromMs && r.ms < toMs)
      .sort((a, b) => (a.ms as number) - (b.ms as number))
      .map((r) => r.id);
  };
}
