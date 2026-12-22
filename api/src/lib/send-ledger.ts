// Send ledger: a person's send is recorded BEFORE it is typed, and a retry of the same send never types it twice
// (send confirm under load, 2026-12-01). <data dir>/state/send-ledger.db, sqlite in WAL mode, Express-free so it is
// unit-tested with `tsx --test`.
//
// Why: under host load the gateway's pane inject (pane lock, session lock, type/Enter/retry) ran past the client's
// 15 s wait. The client then said "Couldn't confirm the agent got it" for a send that had usually landed, and a resend
// typed it a second time. Now a client that names its send (`client_send_id`) gets an answer at once: the row is
// written first, the inject runs, and the route answers 202 `accepted` when the inject is not done within a short wait.
// The final outcome lands on the row (and the status stream's `send` event); the client reads it with
// GET /api/agents/:id/send/:client_send_id.
//
// sends(agent, client_send_id, state, http_status, result, created_at, updated_at): one row per named send, keyed by
// (agent, client_send_id). `result` is the JSON body the route would have answered synchronously, so a late reader
// renders it exactly like an immediate answer. Rows older than KEEP_DAYS are pruned when the ledger opens. A row still
// `accepted` when the ledger opens belongs to a process that died mid-inject: it becomes `unconfirmed`, never retyped.
import Database, { type Database as DB } from 'better-sqlite3';
import { mkdirSync } from 'fs';
import { dirname, join } from 'path';
import { dataDir } from './config.js';

/** A client's name for one send: a uuid or any 8-64 url-safe characters. */
export const CLIENT_SEND_ID_RE = /^[A-Za-z0-9_-]{8,64}$/;

/** accepted: written, inject still running. delivered / queued / held / unknown: the route's own states (unknown = typed
 *  but not confirmed: check the transcript). composer_hold: 409, the person's unsent draft is in the way (result echoes
 *  the payload). refused: any other 4xx. failed: a 5xx other than unknown. unconfirmed: the API restarted mid-inject. */
export type SendLedgerState =
  | 'accepted' | 'delivered' | 'queued' | 'held' | 'unknown' | 'composer_hold' | 'refused' | 'failed' | 'unconfirmed';

export interface SendLedgerEntry {
  agent: string;
  client_send_id: string;
  state: SendLedgerState;
  http_status: number | null;
  result: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
}

export const KEEP_DAYS = 2;

/** A finished send whose words were never typed may be claimed again under the same id: a refusal (bad input, unknown
 *  agent), a composer hold (the force retry "Overwrite draft & send" re-POSTs the same id), or a durable write that
 *  failed after the gateway declined it. Anything that may have reached the pane (delivered, queued, held, unknown,
 *  unconfirmed, any other failure) is never claimed again. */
export function reclaimable(e: Pick<SendLedgerEntry, 'state' | 'result'>): boolean {
  if (e.state === 'refused' || e.state === 'composer_hold') return true;
  return e.state === 'failed' && e.result?.reason === 'durable_write_failed';
}

const SCHEMA = `
CREATE TABLE IF NOT EXISTS sends (
  agent TEXT NOT NULL,
  client_send_id TEXT NOT NULL,
  state TEXT NOT NULL,
  http_status INTEGER,
  result TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (agent, client_send_id)
);
CREATE INDEX IF NOT EXISTS sends_created ON sends (created_at);`;

/** The ledger state for a finished route answer. */
export function stateOf(httpStatus: number, body: Record<string, unknown> | null | undefined): SendLedgerState {
  const s = body?.state;
  const ok = httpStatus >= 200 && httpStatus < 300;
  if (s === 'unknown') return 'unknown';
  if (ok && (s === 'delivered' || s === 'queued' || s === 'held')) return s;
  if (ok) return 'delivered';
  if (httpStatus === 409 && (body?.busy || body?.composer_text || body?.stranded)) return 'composer_hold';
  if (httpStatus >= 400 && httpStatus < 500) return 'refused';
  return 'failed';
}

export function sendLedgerDbPath(root: string = dataDir()): string {
  return join(root, 'state', 'send-ledger.db');
}

interface Row { agent: string; client_send_id: string; state: string; http_status: number | null; result: string | null; created_at: string; updated_at: string }

function entry(r: Row): SendLedgerEntry {
  let result: Record<string, unknown> | null = null;
  try { result = r.result ? JSON.parse(r.result) : null; } catch { result = null; }
  return { agent: r.agent, client_send_id: r.client_send_id, state: r.state as SendLedgerState, http_status: r.http_status,
           result, created_at: r.created_at, updated_at: r.updated_at };
}

export class SendLedger {
  private readonly db: DB;

  constructor(readonly path: string, now: Date = new Date()) {
    mkdirSync(dirname(path), { recursive: true });
    this.db = new Database(path);
    this.db.pragma('journal_mode = WAL');
    this.db.pragma('busy_timeout = 3000');
    // WAL + NORMAL: a commit survives an API crash (the case the ledger exists for) without an fsync per send on the
    // event loop; only a power loss can drop the last commits.
    this.db.pragma('synchronous = NORMAL');
    this.db.exec(SCHEMA);
    // One API process owns the ledger: whatever is still `accepted` now was cut off by the last process's exit.
    this.db.prepare(`UPDATE sends SET state = 'unconfirmed', updated_at = ? WHERE state = 'accepted'`).run(now.toISOString());
    this.db.prepare(`DELETE FROM sends WHERE created_at < ?`).run(new Date(now.getTime() - KEEP_DAYS * 86400 * 1000).toISOString());
  }

  /** Record a new send as `accepted`. Returns null when the caller may type it (a new id, or one whose earlier send
   *  typed nothing: reclaimable), or the existing row when this (agent, client_send_id) was seen before (the caller
   *  answers from the row and types nothing). */
  claim(agent: string, clientSendId: string, now: Date = new Date()): SendLedgerEntry | null {
    const ts = now.toISOString();
    const r = this.db.prepare(
      `INSERT OR IGNORE INTO sends (agent, client_send_id, state, http_status, result, created_at, updated_at)
       VALUES (?, ?, 'accepted', NULL, NULL, ?, ?)`,
    ).run(agent, clientSendId, ts, ts);
    if (r.changes === 1) return null;
    const seen = this.get(agent, clientSendId);
    if (seen && reclaimable(seen)) {
      const again = this.db.prepare(
        `UPDATE sends SET state = 'accepted', http_status = NULL, result = NULL, updated_at = ?
         WHERE agent = ? AND client_send_id = ? AND state = ? AND updated_at = ?`,
      ).run(ts, agent, clientSendId, seen.state, seen.updated_at);
      if (again.changes === 1) return null;
      return this.get(agent, clientSendId);
    }
    return seen;
  }

  /** The route's answer for this send. Only an `accepted` row moves: a finished one is never rewritten. */
  finish(agent: string, clientSendId: string, httpStatus: number, result: Record<string, unknown>, now: Date = new Date()): SendLedgerState {
    const state = stateOf(httpStatus, result);
    this.db.prepare(
      `UPDATE sends SET state = ?, http_status = ?, result = ?, updated_at = ? WHERE agent = ? AND client_send_id = ? AND state = 'accepted'`,
    ).run(state, httpStatus, JSON.stringify(result), now.toISOString(), agent, clientSendId);
    return state;
  }

  get(agent: string, clientSendId: string): SendLedgerEntry | null {
    const r = this.db.prepare(`SELECT * FROM sends WHERE agent = ? AND client_send_id = ?`).get(agent, clientSendId) as Row | undefined;
    return r ? entry(r) : null;
  }

  /** The newest send whose answer carries this message_id (a delivered-steer id is unique: stq_ + 16 random hex), or
   *  null. Read-only: a finished row is never rewritten. */
  findByMessageId(messageId: string): SendLedgerEntry | null {
    const r = this.db.prepare(
      `SELECT * FROM sends WHERE json_extract(result, '$.message_id') = ? ORDER BY created_at DESC LIMIT 1`,
    ).get(messageId) as Row | undefined;
    return r ? entry(r) : null;
  }

  close(): void {
    this.db.close();
  }
}

const ledgers = new Map<string, SendLedger>();

/** The process-wide ledger for a path (default: this install's send-ledger.db). Opened on first use. */
export function sendLedger(path: string = sendLedgerDbPath()): SendLedger {
  let l = ledgers.get(path);
  if (!l) { l = new SendLedger(path); ledgers.set(path, l); }
  return l;
}
