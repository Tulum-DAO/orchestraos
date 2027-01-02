/**
 * Card attach (card guard v2): a seat's reply to the operator that is ABOUT a waiting card ("it's on your card",
 * "approve it when you can") shows that card, answerable, under the reply, whether or not its words name the id.
 * Replaces the Stop hook's refusal (hooks/card_reply_guard.py blocked such a reply until the seat re-sent it with the
 * full id; it now only logs what it would have flagged).
 *
 * WHEN: once per CLOSING reply of a turn the OPERATOR opened. Skipped without a decision: turns opened by seat or
 * machine mail, hook feedback, a task notice, the fleet's "continue" (react-decider personMessage). Decided as
 * "nothing" with no model call: a quiet or acknowledge reply (last line ⤷ quiet / ⤷ continuing), a reply that already
 * names a full id, a reply or message that carries a secret (react-decider sensitive: never sent to a model), no
 * candidate card.
 *
 * HOW (decideTurn):
 *   a. a SHORT id in the reply (apr_<8 hex>, no _<digits>) resolves to its full id in the approvals store, with no
 *      model call. The text's short id already draws the chip (web and iOS), so stampCards leaves it out of `cards`;
 *      the decision is stored for the audit.
 *   b. candidates: the words ranking's top 5 over every waiting card for the operator's message and the reply
 *      (lib/cardAttach.ts rankByWords, the port of approval.py _rank_by_words), then the seat's own waiting cards,
 *      at most 8. None: nothing, no model call.
 *   c. ONE model call (react-decider-model hedgedJson: gpt-4.1-mini, gemini-3.5-flash-lite hedged in after 900 ms,
 *      4 s timeout, keys by reference from <data>/.env.secrets) returns {"id", "confidence", "why"}. Attached only when
 *      it names exactly one id, in the candidate set, at confidence >= 0.8. A timeout, a malformed answer, two ids or
 *      a weak one: nothing.
 *   d. the decision is stored ONCE per reply in <data>/state/card-attach.db (lib/cardAttachStore.ts); stampCards
 *      (lib/turnCards.ts) reads it as its second source on every render, and the SSE tailer re-sends the reply when a
 *      decision lands after it (transcript-tail.ts attachVersion).
 *
 * TRIGGER: the state hook's Stop (hooks/state-event-hook.py rewrites state/agent-events/panes/<pane>.json on every hook
 * event with the session id and the CLI's transcript path), the same signal the react decider's turn-end pass uses. On
 * a Stop the transcript's last ~512 KB is parsed with the chat's own grammar (logParser) and its last turn's opener and
 * closing reply are decided. Chosen over deciding lazily inside finishWindow because Stop is the one signal that the
 * reply is really the CLOSING one (a window cannot tell a closing reply from a mid-turn "running the tests." that a tool
 * call will follow), and it decides whether or not a chat page is open. Claude seats only (the hook is Claude Code's).
 *
 * KILL SWITCH: `state/card-attach.off` (checked per reply: no attach, no model call, no restart) and CARD_ATTACH=0.
 * AUDIT: `logs/card-attach.jsonl`, one row per decided reply (outcome attach, resolved (a short id) or skip; reason,
 * score, candidate ids, model, tokens, latency; for a judged reply `cross` and each judge's {id, confidence, subject},
 * the subject being the model's short name for what both are about: it may name a product or a person, and is dropped
 * when it looks like a secret). No message text itself is logged. The weekly precision section of scripts/card_reply_tripwire.py reads it.
 */
import Database from 'better-sqlite3';
import { execFile } from 'child_process';
import { appendFileSync, closeSync, existsSync, fstatSync, mkdirSync, openSync, readFileSync, readSync, watch,
  type FSWatcher } from 'fs';
import { dirname, join } from 'path';
import { logParser, stripPageContext } from '../routes/chat-transcript.js';
import { personMessage, sensitive } from './react-decider.js';
import { hedgedJson, singleJson, type HedgedAnswer, type JsonPrompt } from './react-decider-model.js';
import { ATTACH_SYSTEM, attachUserText, bareShortIds, candidatesFor, canonAuthor, FULL_ID, judge, ownCard, parseAttach, quietReply,
  type AttachAnswer, type PendingCard } from '../lib/cardAttach.js';
import { hasDecision, putDecision, type AttachRow } from '../lib/cardAttachStore.js';
import { coerceTags, defaultResolveTags } from '../lib/agent-scope.js';
import { resolveMsgStorePath } from '../routes/messages.js';

export type AttachModel = (p: JsonPrompt) => Promise<HedgedAnswer<AttachAnswer> | null>;

/** The live model: the react decider's hedged call, temperature 0, with a strict reading of the answer. */
export function modelAttach(orch: string, f: typeof fetch = fetch, hedgeMs?: number, timeoutMs?: number): AttachModel {
  return (p) => hedgedJson(orch, p, (raw) => parseAttach(raw), f, hedgeMs, timeoutMs);
}

/** The second judge (gm msg_894eddfe): gemini-3.5-flash on its own, the same prompt, a strict reading. $1.50 / $9 per M
 *  tokens (2026-12), about $0.005-0.01 a check with its thinking; it runs only when the first judge picks a card. */
export const STRONG_MODEL = 'gemini-3.5-flash';
export function strongAttach(orch: string, f: typeof fetch = fetch, timeoutMs?: number): AttachModel {
  return (p) => singleJson(orch, STRONG_MODEL, p, (raw) => parseAttach(raw), f, timeoutMs);
}

export const ATTACH_MAX_TOKENS = 200;

/** One reply's verdict over its candidates: the first judge (the cheap hedged call) picks; ANY pick stands only when the
 *  second judge (the strong model), asked on its own, names the same card with its confidence and a subject (judge()).
 *  The eval (gm msg_894eddfe) found the cheap judge alone wrong on the seat's own card too (a build card under a reply
 *  about other work), and picks are rare (6 of 36 replies), so every pick is checked. No second judge: nothing attaches.
 *  `cross` marks a pick of another seat's card (ownCard), for the audit and the eval's split. */
export const STRONG_MAX_TOKENS = 2048;   // gemini 3.x counts its thinking in the output budget
export async function verdict(model: AttachModel, strong: AttachModel | null, agent: string, operator: string, reply: string,
                              cands: PendingCard[]): Promise<{ card: string | null; reason: string; a: HedgedAnswer<AttachAnswer> | null;
                                s: HedgedAnswer<AttachAnswer> | null; cross: boolean }> {
  const ids = new Set(cands.map((c) => c.id));
  const prompt: JsonPrompt = { system: ATTACH_SYSTEM, user: attachUserText(operator, reply, cands, agent), maxTokens: ATTACH_MAX_TOKENS, temperature: 0 };
  let a: HedgedAnswer<AttachAnswer> | null = null;
  try { a = await model(prompt); } catch { a = null; }
  if (!a) return { card: null, reason: 'no-answer', a, s: null, cross: false };
  const v = judge(a.value, ids);
  if (!v.card) return { card: null, reason: v.reason, a, s: null, cross: false };
  const cross = !ownCard(cands.find((c) => c.id === v.card)!, agent);
  if (!strong) return { card: null, reason: 'second-no-judge', a, s: null, cross };
  let s2: HedgedAnswer<AttachAnswer> | null = null;
  try { s2 = await strong({ ...prompt, maxTokens: STRONG_MAX_TOKENS }); } catch { s2 = null; }
  if (!s2) return { card: null, reason: 'second-no-answer', a, s: null, cross };
  const w = judge(s2.value, ids);
  if (w.card !== v.card) return { card: null, reason: w.card ? 'second-disagree' : `second-${w.reason}`, a, s: s2, cross };
  return { card: v.card, reason: cross ? 'attach-cross' : 'attach', a, s: s2, cross };
}

export interface CardAttachDeps {
  /** <data dir>: state/agent-events/panes, state/card-attach.off, state/card-attach.db, logs/card-attach.jsonl. */
  orch: string;
  model: AttachModel;
  /** The second judge every pick must pass (strongAttach). Absent: nothing attaches. */
  strong?: AttachModel | null;
  /** The seat that owns a session id, only while that session is the seat's current one. */
  ownerOf?: (sid: string) => string | null;
  /** Waiting cards and questionnaires, newest first. Default: the approvals store, read-only. */
  pending?: () => PendingCard[];
  /** Full ids that start with a short id (any status), newest first. Default: the approvals store. */
  resolveShort?: (short: string) => string[];
  /** A seat's client scope: its `client:<x>` tag, '' when it has none. Default: the registry + state tags, as the
   *  agents routes scope them (lib/agent-scope.ts). A card is a candidate only for a seat of the same scope. */
  clientOf?: (agent: string) => string;
  now?: () => number;
  /** Tests: no fs.watch, the caller runs onPaneEvent itself. */
  noWatch?: boolean;
  /** How long after a Stop the transcript is read (the CLI's last line lands with the hook). */
  settleMs?: number;
  /** One line to gm when the pane watcher fails (once per outage; gm condition (a), msg_68c9713c). Default: msg_store. */
  alert?: (subject: string, body: string) => void;
  /** First re-watch delay after a watcher error; doubles up to WATCH_RETRY_MAX_MS. */
  retryMs?: number;
  env?: NodeJS.ProcessEnv;
}

export interface TurnInput { agent: string; session: string | null; opener: any; reply: any }

/** A reply older than this when it is decided is backlog (a restart, a late event): never decided. */
export const STALE_MS = 10 * 60_000;
/** A failed pane watcher is re-armed after 30 s, then 60 s, ... up to 10 min between tries, until it holds. */
export const WATCH_RETRY_MS = 30_000;
export const WATCH_RETRY_MAX_MS = 10 * 60_000;

/** The default alert: one msg_store mail to gm, fire and forget (never blocks or throws into the API). */
export function defaultAlert(orch: string, env: NodeJS.ProcessEnv = process.env): (subject: string, body: string) => void {
  return (subject, body) => {
    try {
      const bus = resolveMsgStorePath(env, import.meta.url);
      execFile('python3', [bus, 'send', '--from', 'card-attach', '--to', 'gm', '--type', 'status', '--priority', 'medium',
        '--subject', subject, '--body', body], { cwd: orch, timeout: 15_000 }, () => { /* best effort */ });
    } catch { /* an alert must never take the API down */ }
  };
}
const TAIL_BYTES = 512 << 10;
const SETTLE_MS = 750;

function approvalsPath(orch: string, env: NodeJS.ProcessEnv): string {
  return env.APPROVAL_DB_PATH || join(orch, 'state', 'tasks.db');
}

function withStore<T>(path: string, fallback: T, fn: (db: Database.Database) => T): T {
  if (!existsSync(path)) return fallback;
  let db: Database.Database | null = null;
  try {
    db = new Database(path, { readonly: true, fileMustExist: true });
    return fn(db);
  } catch { return fallback; } finally { try { db?.close(); } catch { /* closed */ } }
}

/** The approvals store's waiting cards and questionnaires, newest first (at most 500 + 200). */
export function defaultPending(orch: string, env: NodeJS.ProcessEnv = process.env): () => PendingCard[] {
  return () => withStore(approvalsPath(orch, env), [] as PendingCard[], (db) => {
    const out: PendingCard[] = [];
    const tryAll = (sqls: string[]): any[] => {
      for (const sql of sqls) { try { return db.prepare(sql).all() as any[]; } catch { /* an older schema: the next */ } }
      return [];
    };
    for (const r of tryAll([
      `SELECT id, from_agent, question AS title, feature, summary, trim(coalesce(block_task,'') || ' ' || coalesce(blocks_what,'')) AS rest,
         created_at FROM approval_requests WHERE status = 'pending' ORDER BY created_at DESC LIMIT 500`,
      `SELECT id, from_agent, question AS title, created_at FROM approval_requests WHERE status = 'pending' ORDER BY created_at DESC LIMIT 500`,
    ])) out.push(r);
    for (const r of tryAll([
      `SELECT id, from_agent, title, feature, summary, created_at FROM questionnaires WHERE status = 'pending' ORDER BY created_at DESC LIMIT 200`,
      `SELECT id, from_agent, title, created_at FROM questionnaires WHERE status = 'pending' ORDER BY created_at DESC LIMIT 200`,
    ])) out.push(r);
    return out.sort((a, b) => String(b.created_at ?? '').localeCompare(String(a.created_at ?? '')));
  });
}

/** Full ids that start with this short id, newest first (approval_requests or questionnaires by its prefix). */
export function defaultResolveShort(orch: string, env: NodeJS.ProcessEnv = process.env): (short: string) => string[] {
  return (short) => withStore(approvalsPath(orch, env), [] as string[], (db) => {
    const table = short.startsWith('qnr_') ? 'questionnaires' : 'approval_requests';
    try {
      return (db.prepare(`SELECT id FROM ${table} WHERE substr(id, 1, ?) = ? ORDER BY created_at DESC LIMIT 3`)
        .all(short.length + 1, `${short}_`) as { id: string }[]).map((r) => r.id);
    } catch { return []; }
  });
}

/** A seat's `client:<x>` tag ('' when none), by its canonical id (a generation id resolves to its root). */
export function defaultClientOf(agent: string): string {
  try {
    const tag = coerceTags(defaultResolveTags(canonAuthor(agent))).find((t) => t.startsWith('client:'));
    return tag ?? '';
  } catch { return ''; }
}

/** The server's own opener rule (lib/turnCards.ts opensTurn). */
function opensTurn(it: any): boolean {
  return it?.kind === 'text' && it.role === 'user' && !it.mid_turn && !it.continues_turn && !it.queued && !it.is_system;
}

/** The last turn of some chat items: its opening line and its closing reply (its last assistant text). */
export function lastTurn(items: any[]): { opener: any; reply: any } | null {
  let s = -1;
  for (let i = items.length - 1; i >= 0; i--) if (opensTurn(items[i])) { s = i; break; }
  if (s < 0) return null;
  for (let i = items.length - 1; i > s; i--) {
    const it = items[i];
    if (it?.kind === 'text' && it.role === 'assistant' && String(it.text ?? '').trim()) return { opener: items[s], reply: it };
  }
  return null;
}

/** A transcript's last bytes as chat items (the chat's grammar; the first partial line dropped). */
export function tailItems(path: string, bytes = TAIL_BYTES): any[] {
  let fd = -1;
  try {
    fd = openSync(path, 'r');
    const size = fstatSync(fd).size;
    const from = Math.max(0, size - bytes);
    const buf = Buffer.alloc(size - from);
    readSync(fd, buf, 0, buf.length, from);
    let text = buf.toString('utf-8');
    if (from > 0) { const nl = text.indexOf('\n'); text = nl >= 0 ? text.slice(nl + 1) : ''; }
    const lines = text.split('\n').filter((l) => l.trim());
    const p = logParser(false);
    const got = p.full(lines);
    return p.finish(got.items, got.state, from === 0);
  } catch { return []; } finally { if (fd >= 0) try { closeSync(fd); } catch { /* closed */ } }
}

export function startCardAttach(deps: CardAttachDeps): { stop: () => void; onPaneEvent: (file: string) => Promise<void>;
  decideTurn: (t: TurnInput) => Promise<AttachRow | null>; inflight: () => Promise<void> } {
  const now = deps.now ?? Date.now;
  const env = deps.env ?? process.env;
  const panes = join(deps.orch, 'state', 'agent-events', 'panes');
  const offPath = join(deps.orch, 'state', 'card-attach.off');
  const logPath = join(deps.orch, 'logs', 'card-attach.jsonl');
  const pending = deps.pending ?? defaultPending(deps.orch, env);
  const resolveShort = deps.resolveShort ?? defaultResolveShort(deps.orch, env);
  const settleMs = deps.settleMs ?? SETTLE_MS;
  const clientOf = deps.clientOf ?? defaultClientOf;
  const busy = new Set<string>();
  const work = new Set<Promise<unknown>>();
  const track = <T>(p: Promise<T>): Promise<T> => { work.add(p); p.finally(() => work.delete(p)).catch(() => {}); return p; };

  const off = () => env.CARD_ATTACH === '0' || existsSync(offPath);
  const log = (row: Record<string, unknown>) => {
    try { mkdirSync(dirname(logPath), { recursive: true }); appendFileSync(logPath, JSON.stringify({ ts: new Date(now()).toISOString(), ...row }) + '\n'); }
    catch { /* the log is bookkeeping, never a gate */ }
  };

  async function decide(t: TurnInput): Promise<AttachRow | null> {
    const uuid = typeof t.reply?.uuid === 'string' ? t.reply.uuid : '';
    if (!uuid || busy.has(uuid) || hasDecision(deps.orch, uuid)) return null;
    const replyAt = Date.parse(String(t.reply?.ts ?? ''));
    if (Number.isFinite(replyAt) && now() - replyAt > STALE_MS) return null;
    if (!personMessage(t.opener)) return null;               // a seat's or a machine's turn: not a decision at all
    const base = { reply_uuid: uuid, agent: t.agent, session: t.session, reply_ts: t.reply?.ts ?? null };
    if (off()) { log({ ...base, outcome: 'skip', reason: 'off' }); return null; }
    busy.add(uuid);
    const t0 = now();
    const done = (card: string | null, reason: string, extra: Partial<AttachRow> & { candidates?: string[] } = {},
                  judges: Record<string, unknown> = {}): AttachRow => {
      const { candidates, ...rest } = extra;
      const row: AttachRow = { ...base, card_id: card, reason, score: null, model: null, tokens_in: null, tokens_out: null,
        why: null, decided_at: new Date(now()).toISOString(), ...rest };
      putDecision(deps.orch, row);
      log({ reply_uuid: uuid, agent: t.agent, session: t.session, outcome: reason === 'short-id' ? 'resolved' : !card ? 'skip' : 'attach',
        reason, card_id: card ?? (reason === 'short-id' ? row.why : null), score: row.score, candidates: candidates ?? [], model: row.model,
        tokens_in: row.tokens_in, tokens_out: row.tokens_out, latency_ms: now() - t0, ...judges });
      return row;
    };
    try {
      const operator = stripPageContext(String(t.opener?.text ?? '')).trim();
      const reply = String(t.reply?.text ?? '').trim();
      if (quietReply(reply)) return done(null, 'quiet');
      if (reply.startsWith('{') || reply.startsWith('[{')) return done(null, 'machine-reply');
      FULL_ID.lastIndex = 0;
      if (FULL_ID.test(reply)) return done(null, 'full-id');
      // a. a short id names its card: resolved without a model call (the text draws the chip itself)
      const shorts = bareShortIds(reply);
      if (shorts.length) {
        // audit only: the text's short id draws the chip, so the row attaches nothing (card_id null, the full id in
        // why). A resolved id of any status or scope never becomes a chip (review r1 M3).
        const full = [...new Set(shorts.flatMap((s) => resolveShort(s).slice(0, 1)))];
        return full.length === 1 ? done(null, 'short-id', { why: full[0], candidates: full }) : done(null, 'short-id-unresolved');
      }
      if (sensitive(operator) || sensitive(reply)) return done(null, 'sensitive');
      // b. candidates
      // only cards in the seat's client scope, and never a card whose text carries a secret: card text goes to the
      // model too (review r1 H1, M1)
      // one registry read per author per decision, not per card (review r2 M-NEW-1: up to 700 waiting cards)
      const scopes = new Map<string, string>();
      const scopeOf = (a: string): string => {
        const k = canonAuthor(a);
        let v = scopes.get(k);
        if (v === undefined) { v = clientOf(a); scopes.set(k, v); }
        return v;
      };
      const scope = scopeOf(t.agent);
      const cards = pending().filter((c) => scopeOf(c.from_agent) === scope
        && !sensitive(`${c.title ?? ''}\n${c.summary ?? ''}\n${c.rest ?? ''}`));
      const cands = candidatesFor(cards, t.agent, operator, reply);
      const ids = cands.map((c) => c.id);
      if (!cands.length) return done(null, 'no-candidates');
      if (off()) { busy.delete(uuid); log({ ...base, outcome: 'skip', reason: 'off' }); return null; }
      // c. the judge (verdict): one cheap call; any pick is re-judged by the strong model
      const r = await verdict(deps.model, deps.strong ?? null, t.agent, operator, reply, cands);
      const models = [r.a?.model, r.s?.model].filter(Boolean).join('+') || null;
      const sum = (x: number | null | undefined, y: number | null | undefined) => (x == null && y == null ? null : (x ?? 0) + (y ?? 0));
      const tokens = { model: models, tokens_in: sum(r.a?.tokensIn, r.s?.tokensIn), tokens_out: sum(r.a?.tokensOut, r.s?.tokensOut) };
      if (off()) { busy.delete(uuid); log({ ...base, outcome: 'skip', reason: 'off', ...tokens }); return null; }
      if (!r.a) return done(null, 'no-answer', { ...tokens, candidates: ids });
      // a subject (and a why) is the model's words: scanned like message text before it is stored or logged (review #1083 r1)
      const subj = (x: string) => (x && !sensitive(x) ? x : null);
      const by = r.s ?? r.a;
      const why = [subj(by.value.subject) ? `subject: ${by.value.subject}` : '', subj(by.value.why) ?? ''].filter(Boolean).join(' · ') || null;
      // both verdicts and the named subject go to the audit (gm msg_b1e65cd9: the weekly precision line reads drift there)
      const judges = { cross: r.cross, first: { id: r.a.value.id, confidence: r.a.value.confidence, subject: subj(r.a.value.subject) },
        second: r.s ? { id: r.s.value.id, confidence: r.s.value.confidence, subject: subj(r.s.value.subject) } : null };
      return done(r.card, r.reason, { ...tokens, score: r.card ? Math.min(r.a.value.confidence, r.s?.value.confidence ?? 1) : r.a.value.confidence,
        why, candidates: ids }, judges);
    } finally {
      busy.delete(uuid);
    }
  }

  const decideTurn = (t: TurnInput) => track(decide(t).catch(() => null));

  async function onPaneEvent(file: string): Promise<void> {
    let ev: any;
    try { ev = JSON.parse(readFileSync(file, 'utf-8')); } catch { return; }
    if (String(ev?.event ?? '') !== 'Stop') return;
    const sid = String(ev?.session_id ?? ''), path = String(ev?.transcript_path ?? '');
    if (!sid || !path) return;
    const agent = deps.ownerOf ? deps.ownerOf(sid) : null;
    if (!agent) return;
    if (off()) return;                                   // nothing read, nothing decided (the per-reply check logs it)
    if (settleMs > 0) await new Promise((r) => setTimeout(r, settleMs));
    const turn = lastTurn(tailItems(path));
    if (!turn) return;
    await decideTurn({ agent, session: sid, opener: turn.opener, reply: turn.reply });
  }

  let watcher: FSWatcher | null = null;
  const timers = new Map<string, NodeJS.Timeout>();
  const alert = deps.alert ?? defaultAlert(deps.orch, env);
  const firstRetry = deps.retryMs ?? WATCH_RETRY_MS;
  let retry: NodeJS.Timeout | null = null;
  let delay = firstRetry;
  let down = false;          // an outage is open: alerted once, re-watching with backoff
  let stopped = false;
  // A watcher error no longer stops the feature until a restart (gm condition (a)): one mail to gm per outage, then
  // the watch is re-armed with backoff; the first watch that holds again closes the outage (logged, no second mail).
  const failed = (why: string) => {
    try { watcher?.close(); } catch { /* already gone */ }
    watcher = null;
    if (stopped) return;
    log({ outcome: 'watch', reason: 'error', error: why.slice(0, 200), retry_ms: delay });
    if (!down) {
      down = true;
      alert('card-attach: pane watcher failed, retrying',
        `The card attach pane watcher stopped (${why.slice(0, 200)}). No reply gets a card chip until it re-arms; ` +
        `retrying every ${Math.round(delay / 1000)} s, backing off to ${WATCH_RETRY_MAX_MS / 60_000} min. One mail per outage.`);
    }
    retry = setTimeout(() => { retry = null; arm(); }, delay);
    delay = Math.min(delay * 2, WATCH_RETRY_MAX_MS);
  };
  function arm(): void {
    if (stopped) return;
    try {
      mkdirSync(panes, { recursive: true });
      watcher = watch(panes, (_type, name) => {
        const f = String(name ?? '');
        // the watched dir itself went away (removed or replaced): Linux ends the watch with no 'error' (review r1 M1)
        if (!existsSync(panes)) { failed('panes dir removed'); return; }
        if (!/^\d+\.json$/.test(f)) return;           // <pane>.json only
        clearTimeout(timers.get(f));
        timers.set(f, setTimeout(() => { timers.delete(f); void track(onPaneEvent(join(panes, f))).catch(() => {}); }, 15));
      });
      watcher.on('error', (e) => failed(String(e)));
      if (down) { down = false; log({ outcome: 'watch', reason: 'recovered' }); }
      delay = firstRetry;
    } catch (e) { failed(String(e)); }
  }
  if (!deps.noWatch) arm();

  return {
    stop: () => {
      stopped = true; watcher?.close(); if (retry) clearTimeout(retry);
      for (const t of timers.values()) clearTimeout(t); timers.clear();
    },
    onPaneEvent,
    decideTurn,
    inflight: async () => { while (work.size) await Promise.all([...work]); },
  };
}
