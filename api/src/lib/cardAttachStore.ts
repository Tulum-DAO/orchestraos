/**
 * The card attach store (card guard v2, services/card-attach.ts): ONE decision per closing reply, stored once and read
 * on every render (never decided per render). <data dir>/state/card-attach.db, a small SQLite file the API process
 * writes. Keyed by the reply's log uuid (a Claude line uuid is unique across sessions), so any window of the chat that
 * holds the reply (the poll route, the SSE tailer, an older page) reads the same decision.
 *
 * A decision is `card_id` (the card the reply is about) or null (decided: nothing), with why (`reason`), the model's
 * confidence (`score`), the model and its token counts. lib/turnCards.ts stampCards reads the attached ids as its
 * second source. The SSE tailer reads `attachVersion(session)` so a decision that lands after the reply was sent makes
 * it re-read an unchanged log and re-send the reply with its card (services/transcript-tail.ts).
 * Fail-open: a store that cannot be opened attaches nothing.
 */
import Database from 'better-sqlite3';
import { existsSync, mkdirSync } from 'fs';
import { dirname, join } from 'path';

export interface AttachRow {
  reply_uuid: string;
  agent: string;
  session: string | null;
  reply_ts: string | null;
  card_id: string | null;
  reason: string;
  score: number | null;
  model: string | null;
  tokens_in: number | null;
  tokens_out: number | null;
  why: string | null;
  decided_at: string;
}

/** (uuids) -> each uuid's attached card id (only uuids with a card). */
export type AttachedFor = (uuids: string[]) => Map<string, string>;

const DDL = `CREATE TABLE IF NOT EXISTS decisions (
  reply_uuid TEXT PRIMARY KEY,
  agent      TEXT NOT NULL,
  session    TEXT,
  reply_ts   TEXT,
  card_id    TEXT,
  reason     TEXT NOT NULL,
  score      REAL,
  model      TEXT,
  tokens_in  INTEGER,
  tokens_out INTEGER,
  why        TEXT,
  decided_at TEXT NOT NULL
)`;

export const attachDbPath = (orch: string): string => join(orch, 'state', 'card-attach.db');

const handles = new Map<string, Database.Database>();
/** Per session: bumped on every decision that attaches a card (the tailer's re-read signal). */
const versions = new Map<string, number>();

function open(path: string, create: boolean): Database.Database | null {
  const kept = handles.get(path);
  if (kept) return kept;
  if (!create && !existsSync(path)) return null;
  try {
    mkdirSync(dirname(path), { recursive: true });
    const db = new Database(path);
    db.pragma('journal_mode = WAL');
    db.exec(DDL);
    handles.set(path, db);
    return db;
  } catch {
    return null;
  }
}

/** Whether a decision exists for this reply. */
export function hasDecision(orch: string, uuid: string): boolean {
  try {
    const db = open(attachDbPath(orch), false);
    return !!db?.prepare('SELECT 1 FROM decisions WHERE reply_uuid = ?').get(uuid);
  } catch { return false; }
}

/** Store a decision once: a second one for the same reply is ignored (the first stands). True when stored. */
export function putDecision(orch: string, row: AttachRow): boolean {
  try {
    const db = open(attachDbPath(orch), true);
    if (!db) return false;
    const r = db.prepare(`INSERT OR IGNORE INTO decisions (reply_uuid, agent, session, reply_ts, card_id, reason, score,
      model, tokens_in, tokens_out, why, decided_at) VALUES (@reply_uuid, @agent, @session, @reply_ts, @card_id, @reason,
      @score, @model, @tokens_in, @tokens_out, @why, @decided_at)`).run(row);
    if (r.changes && row.card_id && row.session) versions.set(row.session, (versions.get(row.session) ?? 0) + 1);
    return r.changes > 0;
  } catch { return false; }
}

export function getDecision(orch: string, uuid: string): AttachRow | null {
  try {
    const db = open(attachDbPath(orch), false);
    return (db?.prepare('SELECT * FROM decisions WHERE reply_uuid = ?').get(uuid) as AttachRow | undefined) ?? null;
  } catch { return null; }
}

/** The re-read signal for one session's tailer: changes when a decision attaches a card to one of its replies. */
export function attachVersion(session: string | null): number {
  return session ? versions.get(session) ?? 0 : 0;
}

/** The kill switch (state/card-attach.off or CARD_ATTACH=0): no new decision, and no decided chip is shown. */
export function attachOff(orch: string, env: NodeJS.ProcessEnv = process.env): boolean {
  return env.CARD_ATTACH === '0' || existsSync(join(orch, 'state', 'card-attach.off'));
}

/** What a kept first page and an open stream key on: the session's version AND the kill switch, so turning the switch
 *  on drops chips already on screen, with no restart (review r2 M-NEW-2). */
export function attachSig(session: string | null, orch: string, env: NodeJS.ProcessEnv = process.env): string {
  return `${attachVersion(session)}${attachOff(orch, env) ? ':off' : ''}`;
}

/** The live reader for stampCards: the attached card of each uuid. A store not made yet is nothing (never created
 *  by a read). */
export function defaultAttachedFor(orch: string, env: NodeJS.ProcessEnv = process.env): AttachedFor {
  return (uuids) => {
    const out = new Map<string, string>();
    // The kill switch hides every decided chip at once, not only new decisions (review r1 M2): no restart, no db edit.
    if (attachOff(orch, env)) return out;
    const want = [...new Set(uuids.filter((u) => typeof u === 'string' && u))];
    if (!want.length) return out;
    try {
      const db = open(attachDbPath(orch), false);
      if (!db) return out;
      for (let i = 0; i < want.length; i += 400) {
        const part = want.slice(i, i + 400);
        const rows = db.prepare(`SELECT reply_uuid, card_id FROM decisions WHERE card_id IS NOT NULL AND reply_uuid IN
          (${part.map(() => '?').join(',')})`).all(...part) as { reply_uuid: string; card_id: string }[];
        for (const r of rows) out.set(r.reply_uuid, r.card_id);
      }
    } catch { /* fail-open: nothing attached */ }
    return out;
  };
}

/** Tests: close and forget every handle (a test's temp dir is removed at exit). */
export function closeAttachStores(): void {
  for (const db of handles.values()) try { db.close(); } catch { /* closed */ }
  handles.clear();
  versions.clear();
}
