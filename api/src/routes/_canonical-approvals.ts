/**
 * _canonical-approvals.ts — the ONE Node-side bridge to the canonical approval
 * service (SPEC all-model-parity §4 service boundary). BOTH web routes
 * (unified-approvals.ts + the legacy approvals.ts) reach `approval_requests`
 * ONLY through this module, which shells to `scripts/approval.py` — the single
 * ApprovalStore writer that iOS/watch/gateway also use. The Node side NEVER
 * imports the store or mutates tasks.db directly: one service, N thin callers,
 * so a web answer produces the SAME canonical transition (record_answer ->
 * fire_resume) as every other surface. This is what closes the split-brain the
 * VERIFY doc found (web wrote a filesystem store + a dead queue/inbox lane that
 * never reached the ledger, so watch/iOS never resolved a web answer).
 *
 * Isolation seams (mirror approval.py's APPROVAL_DB_PATH rationale — hermetic
 * tests drive the canonical service against a scratch DB):
 *   ORCHESTRA_DIR         — the orchestra root (filesystem stores, inbox, learning.db)
 *   ORCHESTRA_SCRIPTS_DIR — where approval.py lives (defaults to $ORCHESTRA_DIR/scripts).
 *                           Split out so a test can point the filesystem paths at a
 *                           scratch dir while still running the REAL service code.
 *   APPROVAL_DB_PATH      — inherited by the python child (execFile inherits env),
 *                           so the canonical read/write hit the scratch tasks.db.
 */
import { execFile, execFileSync } from 'child_process';
import { join } from 'path';
import { statSync } from 'fs';
import { createHash } from 'crypto';
import Database from 'better-sqlite3';
import { loadConfig } from '../lib/config.js';
import { CODE_ROOT } from '../lib/codeRoot.js';
import type { CardLink } from '../lib/cardLink.js';

const ORCHESTRA = process.env.ORCHESTRA_DIR || loadConfig().dataDir;
const SCRIPTS = process.env.ORCHESTRA_SCRIPTS_DIR || join(CODE_ROOT, 'scripts');   // code, not data (lib/codeRoot.ts)
const APPROVAL_CLI = join(SCRIPTS, 'approval.py');
const TASKS_DB = process.env.APPROVAL_DB_PATH || join(ORCHESTRA, 'state', 'tasks.db');   // same default as approval_config.db_path()

export interface CanonicalRow {
  id: string;
  from_agent: string;
  question: string;
  op_key: string | null;
  options: string[];
  status: string;
  created_at: string;
  kind: string | null;
  summary: string | null;
  risk_level: string | null;
  reversibility: string | null;
  feature: string | null;
  provider: string | null;
  // gm-mine-menu-card seam 1: the structured menu blob (question/options[{n,
  // label,input_kind}]) `approval.py pending --json` now emits via the SAME
  // parser (watch_gateway._menu) the gateway's /pending-approvals uses. None
  // for non-menu rows / legacy rows. Additive — every field above is
  // unchanged.
  menu?: { options?: Array<{ n: string; label: string; input_kind?: string; detail?: string }>; [k: string]: any } | null;
  /** A task for you that was snoozed: when it comes back (ISO). Null / absent otherwise, and on an install whose
   *  human_task columns are not armed. */
  snoozed_until?: string | null;
  /** A waiting card whose last tap was not sent: why, in plain words, and "tap your answer again". Null otherwise. */
  not_sent?: string | null;
  /** The row's evidence JSON as stored (a string), additive. An outward-action card carries
   *  `evidence.action` = {hash, action, state, reason, updated_at} (docs/OUTWARD_ACTIONS.md). */
  evidence?: string | null;
  /** The card's one button (scripts/card_link.py), already checked by approval.py: https (http only for
   *  localhost), url <= 4096, label <= 60. Null / absent when it has none. A secure form's link is
   *  menu.secret.link instead (contract/notes/card-links-and-secret-forms.md). */
  link?: CardLink | null;
  /** The person-job this card belongs to (scripts/card_job.py, contract now-tray v1.6), already checked by
   *  approval.py. Null / absent when it has none. */
  job_id?: string | null;
  /** What is already done for that job, one line (scripts/card_job.py). Null / absent when it has none. */
  prep_done?: string | null;
}

/** A button on a card: open `url`, labelled `label` (checked by lib/cardLink). */
export type { CardLink };

export interface AnswerResult {
  ok: boolean;
  applied?: boolean;
  error?: string;
  /** Why a safety-gate card refused this caller (error 'agent_cannot_answer_gate_card'; plan Task 7a). */
  why?: string;
  id: string;
  status?: number;
  /** A task for you that was snoozed: answered ok, nothing recorded, still waiting (watch_gateway.apply_answer). */
  snoozed?: boolean;  /** approval.py ran past its time: the answer may or may not be saved (the resume runs after the save, inside the
   *  same call). A 504, never "refused". */
  unconfirmed?: boolean;
  /** A write-in that is a question: nothing recorded, the card stays waiting, the words went to `sent_to`. */
  asked?: boolean;
  sent_to?: string | null;
}

/** Who is on the other end of an answer request, for approval.py's caller check (plan Task 7a). */
export interface AnswerPeer {
  /** '<ip>|<port>|<server port>' of this request's own socket. */
  peer?: string;
  /** The dashboard proxy's `x-orchestra-peer` header: the proxy's own client, in the same form. */
  forwardedPeer?: string;
  /** The last X-Forwarded-For entry (Tailscale Serve's client address). */
  forwardedFor?: string;
}

const PEER_SPEC = /^[0-9A-Fa-f:.]{2,45}\|\d{1,5}\|\d{1,5}$/;
const ADDR = /^[0-9A-Fa-f:.]{2,45}$/;

function header1(req: { headers?: Record<string, unknown> }, name: string): string {
  const v = req.headers?.[name];
  return String(Array.isArray(v) ? v[0] : v ?? '').trim();
}

/**
 * The request's peer description. Only well-formed values are passed on; approval.py treats anything it cannot
 * resolve as unknown (refused on a gate card), so a malformed or missing value never makes an agent a person.
 */
export function answerPeer(req: {
  socket?: { remoteAddress?: string; remotePort?: number; localPort?: number } | null;
  headers?: Record<string, unknown>;
}): AnswerPeer {
  const out: AnswerPeer = {};
  const s = req.socket;
  const own = s ? `${s.remoteAddress ?? ''}|${s.remotePort ?? ''}|${s.localPort ?? ''}` : '';
  if (PEER_SPEC.test(own)) out.peer = own;
  const fwd = header1(req, 'x-orchestra-peer');
  if (PEER_SPEC.test(fwd)) out.forwardedPeer = fwd;
  const xff = header1(req, 'x-forwarded-for').split(',').pop()?.trim() ?? '';
  if (ADDR.test(xff)) out.forwardedFor = xff;
  return out;
}

/** HTTP status for a refused canonical answer: a gate card or a reply card's Send refusing an agent is 403, anything
 *  else 400. */
export function answerRefusalStatus(result: AnswerResult): number {
  if (result.unconfirmed) return 504;   // timed out: the answer may well be saved (answerFailure)
  if (result.error === 'question_not_sent') return 502;   // his question could not be mailed: nothing was recorded
  return result.error === 'agent_cannot_answer_gate_card' || result.error === 'agent_cannot_send' ? 403 : 400;
}

/**
 * The canonical PENDING feed (status='pending' rows) — the web GET unions this
 * with the frozen filesystem store (§2.3 dual-read). Read-only; a failure to
 * reach the service degrades to an empty canonical set (the filesystem read
 * still renders), never a 500.
 */
export function readCanonicalPending(): CanonicalRow[] {
  return readCanonicalPendingOrNull() ?? [];
}

/**
 * What the feed is made of: a hash of the very rows `approval.py pending` reads (pending_to_notify: every column of
 * every pending approval_requests row). Any change to the feed changes it (a new card, an answer or a retire from
 * any process, a note on a pending card), and nothing else does: tasks.db also holds the fleet's mail, and keyed on
 * the file the cache turned over with every message (gm 2026-12-03: 12 runs a minute). One in-process read, no fork.
 * Falls back to the file stamp when the table cannot be read (no such table: a scratch db).
 */
let stampDb: { ino: string; db: Database.Database } | null = null;
let noRows: { ino: string; at: number } | null = null;     // this file had no readable approval_requests
function pendingRowsStamp(): string | null {
  let ino: string;                             // inode + birth time: a recreated file can reuse the inode number
  try { const st = statSync(TASKS_DB); ino = `${st.ino}:${st.birthtimeMs}`; } catch { return null; }
  // Opening a WAL database touches its -shm, which is in the file stamp: a file that could not be read this way
  // is not opened again (for CANONICAL_TTL_MS, or until it is replaced), or every read would change the stamp.
  if (noRows && noRows.ino === ino && Date.now() - noRows.at < CANONICAL_TTL_MS) return null;
  try {
    if (stampDb?.ino !== ino) {                // first read, or tasks.db was replaced (a restore)
      try { stampDb?.db.close(); } catch { /* already closed */ }
      stampDb = { ino, db: new Database(TASKS_DB, { readonly: true, fileMustExist: true }) };
    }
    const rows = stampDb.db.prepare("SELECT * FROM approval_requests WHERE status='pending' ORDER BY created_at ASC").raw().all();
    noRows = null;
    return `rows:${createHash('sha1').update(JSON.stringify(rows)).digest('hex')}`;
  } catch {
    try { stampDb?.db.close(); } catch { /* already closed */ }
    stampDb = null;
    noRows = { ino, at: Date.now() };
    return null;
  }
}

/** mtime+size of tasks.db and its WAL/SHM: any writer (the API, a gateway answer, the python CLI) changes it. */
function tasksDbStamp(): string {
  return pendingRowsStamp() ?? [TASKS_DB, `${TASKS_DB}-wal`, `${TASKS_DB}-shm`].map((f) => {
    try { const st = statSync(f); return `${st.mtimeMs}:${st.size}`; } catch { return '-'; }
  }).join('|');
}

/** A backstop only: the rows stamp above already drops the kept feed on any change to it. */
export const CANONICAL_TTL_MS = 30_000;
/** How long the last good rows may stand in for a failing CLI before the list goes empty instead. */
export const CANONICAL_FALLBACK_MAX_AGE_MS = 60_000;
let canonicalCache: { at: number; stamp: string; rows: CanonicalRow[]; stale: boolean } | null = null;
let canonicalInflight: { stamp: string; promise: Promise<CanonicalRow[]> } | null = null;

/**
 * Mark the kept feed stale (an answer through this process did change it; the stamp catches every other
 * writer): the next read runs the CLI, and the old rows stay only as the fallback for a failed read.
 */
export function invalidateCanonicalPendingCache(): void {
  if (canonicalCache) canonicalCache.stale = true;   // `at` stays: it dates the rows for the fallback below
  canonicalInflight = null;          // a read already running may predate the write: nobody else joins it
}

/**
 * The pending feed for the list routes: one `approval.py pending --json` per stamp (tasksDbStamp: the pending
 * rows themselves), shared by the concurrent requests that saw that stamp (a stamp change or an answer starts
 * another run), and kept while the stamp is unchanged, for at most CANONICAL_TTL_MS; the event loop never
 * blocks. A change to a pending row by ANY process changes the stamp, so a gateway answer drops from the web
 * feed on the next read (the resolve-everywhere
 * contract, api/test/unified-approvals-canonical.test.mjs c2). A failed read is never kept: it returns
 * the last good rows while they are younger than CANONICAL_FALLBACK_MAX_AGE_MS, else []. Those rows may
 * predate an answer (they are marked stale, not dropped), so while the CLI is failing a just-answered
 * card can show as pending for up to that long; before this change the list went empty instead. A read
 * never overwrites rows fetched by a read that started after it.
 */
export function readCanonicalPendingCached(): Promise<CanonicalRow[]> {
  const stamp = tasksDbStamp();
  const now = Date.now();
  if (canonicalCache && !canonicalCache.stale && canonicalCache.stamp === stamp && now - canonicalCache.at < CANONICAL_TTL_MS) {
    return Promise.resolve(canonicalCache.rows);
  }
  if (canonicalInflight && canonicalInflight.stamp === stamp) return canonicalInflight.promise;
  const mine: { stamp: string; promise: Promise<CanonicalRow[]> } = { stamp, promise: undefined as unknown as Promise<CanonicalRow[]> };
  const started = now;
  mine.promise = (async () => {
    const rows = await readCanonicalPendingAsync();
    if (rows) {
      if (!canonicalCache || canonicalCache.at <= started) canonicalCache = { at: Date.now(), stamp, rows, stale: false };
      return rows;
    }
    const fallbackFresh = canonicalCache && Date.now() - canonicalCache.at < CANONICAL_FALLBACK_MAX_AGE_MS;
    return fallbackFresh ? canonicalCache!.rows : [];
  })().finally(() => { if (canonicalInflight === mine) canonicalInflight = null; });
  canonicalInflight = mine;
  return mine.promise;
}

/** Same pending feed as readCanonicalPendingOrNull, without blocking the Node event loop. */
export function readCanonicalPendingAsync(): Promise<CanonicalRow[] | null> {
  return new Promise((resolve) => {
    execFile('python3', [APPROVAL_CLI, 'pending', '--json'], {
      timeout: 5000,
      encoding: 'utf-8',
    }, (err, out) => {
      if (err) { resolve(null); return; }
      try {
        const rows = JSON.parse(String(out).trim());
        resolve(Array.isArray(rows) ? rows : null);
      } catch {
        resolve(null);
      }
    });
  });
}

/** One ended card as `approval.py history --json` prints it: the pending row's shape plus how it ended. A
 *  questionnaire joins as kind 'questionnaire' (options [], no answer fields) with its `questionnaire` counts. */
export interface CanonicalHistoryRow extends CanonicalRow {
  answered_at: string | null;
  discarded_at: string | null;
  retired_at?: string | null;
  answer: string | null;
  answer_text: string | null;
  option_n: string | null;
  answer_surface: string | null;
  answered_by: string | null;
  /** The answering device's LABEL only (never its paired-device id), or null. */
  answer_device: string | null;
  retired?: { by: string | null; reason: string | null; superseded_by: string | null; at: string | null };
  questionnaire?: { question_count: number; answered_count: number; draft_rev: number };
  questions?: unknown[];
}

export interface HistoryQuery {
  limit: number;
  before?: string | null;
  /** With `before` only: the keyset cursor (ended, id) of a page's last row, so rows ending on one stamp are not
   *  skipped at a page boundary. */
  before_id?: string | null;
  since?: string | null;
  agent?: string | null;
}

/** The approval.py argv for one history read. Values go in the --flag=value form (a value starting with "-" is
 *  never read as a flag of its own). */
export function canonicalHistoryArgv(q: HistoryQuery): string[] {
  const args = [APPROVAL_CLI, 'history', '--json', `--limit=${q.limit}`];
  if (q.before) args.push(`--before=${q.before}`);
  if (q.before && q.before_id) args.push(`--before-id=${q.before_id}`);
  if (q.since) args.push(`--since=${q.since}`);
  if (q.agent) args.push(`--agent=${q.agent}`);
  return args;
}

/**
 * The answered-card history (newest-ended first), from the ONE canonical service: `approval.py history --json`,
 * the same ended rows the gateway's GET /history serves the phone. Not cached: a history page is read on demand,
 * not polled. Throws when it cannot be read (a timeout, a crash, bad JSON), so the route answers 503 rather than an
 * empty history that reads as "nothing was ever answered".
 */
export function readCanonicalHistory(q: HistoryQuery): Promise<CanonicalHistoryRow[]> {
  return new Promise((resolve, reject) => {
    execFile('python3', canonicalHistoryArgv(q), {
      timeout: 10000,
      encoding: 'utf-8',
      maxBuffer: 32 * 1024 * 1024,
    }, (err, out) => {
      if (err) { reject(new Error(`approval.py history failed: ${err.message.split('\n')[0]}`)); return; }
      try {
        const rows = JSON.parse(String(out).trim());
        if (!Array.isArray(rows)) throw new Error('not a list');
        resolve(rows);
      } catch (e: any) {
        reject(new Error(`approval.py history printed no JSON list: ${e?.message || e}`));
      }
    });
  });
}

/** The pending rows, or null when they could not be read (a timeout, a crash, bad JSON). An authorization
 *  check uses this one, so "could not read" is never mistaken for "no such card" (fail closed). */
export function readCanonicalPendingOrNull(): CanonicalRow[] | null {
  try {
    const out = execFileSync('python3', [APPROVAL_CLI, 'pending', '--json'], {
      timeout: 5000,
      encoding: 'utf-8',
    });
    const rows = JSON.parse(out.trim());
    return Array.isArray(rows) ? rows : null;
  } catch {
    return null;
  }
}

/**
 * The surface an answer is recorded under. The web route is the trusted origin, so it picks: a
 * client may ask for `chat` (answered from a chat thread on the web) and gets it; anything else,
 * including a claim to be the phone or the watch, is `web`, as before the hint existed.
 */
export function answerSurface(raw: unknown): 'web' | 'chat' {
  return raw === 'chat' ? 'chat' : 'web';
}

/** A chat seat from a request body: a seat-shaped name (what card_chat_notice.CHAT_SEAT_RE accepts) or undefined. */
export function chatSeatOf(raw: unknown): string | undefined {
  return typeof raw === 'string' && /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(raw) ? raw : undefined;
}

/** The approval.py argv for one answer. Split out so the surface mapping is tested without a shell-out. */
export function canonicalAnswerArgv(
  id: string,
  answer: string,
  text?: string,
  extra?: { optionN?: string; answerText?: string },
  opts?: { surface?: unknown; peer?: AnswerPeer; chatSeat?: unknown },
): string[] {
  // R7d attribution: the web route holds the authenticated web session, so it
  // asserts the provenance tags server-side across the shell boundary —
  // surface web (or chat, see answerSurface), answered_by='operator' (a client can
  // never set these; this bridge is the trusted origin). Provenance only; never gates an authz call.
  const args = [APPROVAL_CLI, 'answer', '--id', id, '--answer', answer,
                '--surface', answerSurface(opts?.surface), '--answered-by', 'operator'];
  // Words go in the --flag=value form: a note or reason that starts with "-" ("--help", "-nope") is then a value,
  // never read by argparse as a flag of its own (which refused the answer and printed the help).
  if (text) args.push(`--text=${text}`);
  if (extra?.optionN) args.push('--option-n', extra.optionN);
  if (extra?.answerText) args.push(`--answer-text=${extra.answerText}`);
  // The seat whose chat the chip was answered in (#988's notice, scripts/card_chat_notice.py): a seat name or nothing.
  const seat = chatSeatOf(opts?.chatSeat);
  if (seat) args.push('--chat-seat', seat);
  // Task 7a: who is calling. Always a peer flag (a missing socket reads as unknown, never as a person).
  const peer = opts?.peer;
  args.push('--peer', peer?.peer || 'unknown');
  if (peer?.forwardedPeer) args.push('--forwarded-peer', peer.forwardedPeer);
  if (peer?.forwardedFor) args.push('--forwarded-for', peer.forwardedFor);
  return args;
}

/**
 * Land a the operator answer on a canonical row through the ONE state machine. `answer`
 * is the raw verb (approve/deny/hold/accept/respond/option) — ALL validation
 * (menu/option/free-text/qnr_/perm:) lives in watch_gateway.apply_answer, which
 * the service invokes; this bridge re-implements NONE of it. On a validation
 * refusal the CLI exits non-zero but still prints the JSON verdict to stdout,
 * so we recover it from the thrown error's stdout.
 *
 * `extra.optionN` / `extra.answerText` are additive (gm-mine-menu-card seam
 * 1/2): a kind='menu' row answers with `answer='option'` plus one or both,
 * forwarded verbatim to `approval.py answer --option-n --answer-text` — the
 * SAME flags watch/iOS's answer path already validates (A1/A2/A3 live in
 * watch_gateway.apply_answer, re-implemented NOWHERE here).
 */
export function canonicalAnswer(
  id: string,
  answer: string,
  text?: string,
  extra?: { optionN?: string; answerText?: string },
  opts?: { surface?: unknown; peer?: AnswerPeer; chatSeat?: unknown },
): AnswerResult {
  const args = canonicalAnswerArgv(id, answer, text, extra, opts);
  try {
    const out = execFileSync('python3', args, { timeout: 15000, encoding: 'utf-8' });
    invalidateCanonicalPendingCache();
    return JSON.parse(out.trim());
  } catch (err: any) {
    return answerFailure(err, id);
  }
}

/** The approval.py argv to reopen a card friday answered by voice. Words in the --flag=value form (a reason that starts
 *  with "-" stays a value); always a --peer (a missing socket reads as unknown, never as a person). */
export function voiceReopenArgv(id: string, why: unknown, peer?: AnswerPeer): string[] {
  const args = [APPROVAL_CLI, 'reopen-voice', '--id', id];
  if (typeof why === 'string' && why.trim()) args.push(`--why=${why}`);
  args.push('--peer', peer?.peer || 'unknown');
  if (peer?.forwardedPeer) args.push('--forwarded-peer', peer.forwardedPeer);
  if (peer?.forwardedFor) args.push('--forwarded-for', peer.forwardedFor);
  return args;
}

/** Reopen a card friday answered by voice through the ONE core (watch_gateway.voice_reopen): its verdict carries its
 *  own HTTP status (404 / 403 / 423 / 200). A crash or a timeout is a plain 502 that says to check the card. */
export function canonicalVoiceReopen(id: string, why: unknown, peer?: AnswerPeer): { status: number; body: Record<string, unknown> } {
  try {
    const out = execFileSync('python3', voiceReopenArgv(id, why, peer), { timeout: 15000, encoding: 'utf-8' });
    invalidateCanonicalPendingCache();
    const v = JSON.parse(out.trim());
    const { status, ...body } = v;
    return { status: Number(status) || 200, body };
  } catch (err: any) {
    try {
      const v = JSON.parse(((err?.stdout ?? '') as string).toString().trim());
      if (v && typeof v === 'object' && !Array.isArray(v)) {
        invalidateCanonicalPendingCache();
        const { status, ...body } = v;
        return { status: Number(status) || 502, body };
      }
    } catch { /* not a verdict */ }
    console.error(`[approvals] voice reopen for ${id} failed: ${err?.message || err}`);
    return { status: 502, body: { ok: false, error: 'The reopen could not be confirmed: check the card before trying again.', id } };
  }
}

/**
 * A failed `approval.py answer` as the answer's result. A refusal prints its JSON verdict to stdout and exits
 * non-zero: that verdict is the result (a 400 / 403). A timeout is not a refusal: the answer is saved before the
 * resume fires inside the same call, so it may well be saved; it is a 504 that says to check the card first. Anything
 * else (a crash, a parse error) is a plain reason. The thrown error's message holds the whole python command line
 * (the server's path, the caller's peer, the card id), which goes to the server log and never into a response.
 */
export function answerFailure(err: any, id: string): AnswerResult {
  const stdout = (err?.stdout ?? '').toString();
  try {
    const verdict = JSON.parse(stdout.trim());
    if (verdict && typeof verdict === 'object' && !Array.isArray(verdict)) return verdict;
  } catch { /* not a verdict */ }
  console.error(`[approvals] answer for ${id} failed: ${err?.message || err}`);
  if (err?.code === 'ETIMEDOUT') {
    return { ok: false, unconfirmed: true, error: 'the answer could not be confirmed: check the card before answering again', id };
  }
  return { ok: false, error: 'the answer could not be recorded', id };
}
