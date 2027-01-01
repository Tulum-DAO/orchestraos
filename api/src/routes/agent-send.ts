/**
 * B1 — POST /api/agents/:id/send (Agent Page v1, DEC-1789508247033721, contracts D1-D6).
 *
 * The missing bridge from the web composer to a live agent pane: text (+
 * upload refs) -> verified pane inject (watch_gateway.py :9091 /agent-message,
 * the SAME parser-confirmed `verified_inject` transport agents.ts's
 * `gatewayInject` already uses for /api/agents/:id/inject — reimplemented here
 * rather than imported because agents.ts is a shared file this builder does
 * not touch). Never re-implements the inject heuristics: this module only
 * calls the gateway HTTP endpoint and classifies its honest response.
 *
 * D1/D2/D3 (never drop, held escalates, never inject into a menu/permission
 * prompt): when the gateway can't inject because the pane is showing a
 * prompt, is stopped/stalled, or is unreachable, this route falls back
 * durable-first to msg_store.py (state = truth) rather than dropping the
 * message. Two distinct busy shapes:
 *   - the pane has a menu/permission prompt up (`state === 'waiting'`) ->
 *     durable write + {state:'held'} (explicitly blocked on a prompt).
 *   - any other non-composer busy/unreachable case -> durable write +
 *     {state:'queued'} (ordinary backlog, no visible blocker).
 * A MID-TURN 'working' SEAT IS NO LONGER HELD — it is INJECTED. Claude Code queues a
 * message natively while a turn is running and surfaces it inside that turn, so holding one
 * made a reachable agent unreachable from chat: the CLI sat there accepting the very message
 * the dashboard refused to send. The gateway now gates on whether the composer ACCEPTS INPUT
 * rather than on state (live gateway 6f993183d2; the web half is lib/composerGate.ts).
 * Measured end-to-end 2026-10-06 against a seat that was mid-turn WITH a sub-agent running:
 * {state:'delivered', attempts:1}, and it arrived inside that seat's running turn.
 * `accepts:['held']` below is still correct and still load-bearing: the gateway holds for the
 * cases where a keystroke would do damage or nothing at all — a menu or permission prompt on
 * screen, or a pane that is not running. Control, same day: an offline seat answered
 * {state:'queued'}, i.e. durable, NOT injected.
 *
 * D4 (composer-hold): when the pane has the operator's own unsubmitted typed text, or
 * a stranded_input state, this is NOT a queue-and-forget case — it is the
 * same 409-with-retained-payload contract agents.ts's /:id/inject already
 * gives ChatInput.tsx (busy.attemptText + force retry). We echo `payload`
 * back on the 409 so a client can re-POST with force:true.
 *
 * D5 (capability gate): the {state} enum response is returned ONLY to clients
 * that advertise 'send-states' (client_caps body field or the
 * X-Client-Capabilities header, comma/space separated — same convention as
 * unified-approvals.ts's clientHydratesMultipart). Older clients get the
 * legacy {ok:true}/{ok:false,error} shape.
 *
 * D6 (parser-confirmed submit only): the ONLY submit path is verified_inject
 * via the gateway's /agent-message; this route never sends raw keystrokes and
 * never guesses at composer state itself.
 */
import { Router, type Request, type Response } from 'express';
import { readFileSync, statSync, existsSync, appendFileSync } from 'fs';
import { execFileSync } from 'child_process';
import { join } from 'path';
import { mkdtempSync, writeFileSync, rmSync } from 'fs';
import { tmpdir } from 'os';
import { getRegistry } from '../services/state-reader.js';
import { loadConfig } from '../lib/config.js';
import { actingAgent, principal } from '../lib/principal.js';
import { deliverNow as gatewayDeliverNow, defaultDeliverNowDeps, DELIVER_NOW_ID } from '../lib/deliverNow.js';
import { gatewayTokenFile } from '../lib/gateway-token.js';
import { resolveMsgStorePath } from './messages.js';
import { readMessageDelivery } from './agent-messages.js';
import { agentScopeParam } from '../lib/agent-scope.js';
import { gatewayUrl } from '../lib/gateway-url.js';
import { sanitizeDisplayName } from '../lib/displayName.js';
import { replyToStore, validateReplyTo, type ReplyTo, type SentReply } from '../lib/reply-to-store.js';
import { CLIENT_SEND_ID_RE, sendLedger, stateOf, type SendLedger, type SendLedgerEntry } from '../lib/send-ledger.js';
import { broadcastSend, onSteerDelivered, type SendEvent } from '../services/status-stream.js';

const ORCHESTRA_DIR = process.env.ORCHESTRA_DIR || loadConfig().dataDir;   // the same rule as lib/db.ts
const UPLOADS_DIR = join(ORCHESTRA_DIR, 'state', 'uploads');
// msg_store.py is CODE, so it lives in the CHECKOUT, not the data dir. This was
// join(ORCHESTRA_DIR, 'msg_store.py') — a path that has never existed — so the durable-first
// fallback below shelled out to a missing file and returned
// {state:'held', reason:'durable_write_failed'} at HTTP 502. That is the safety net for
// exactly the case this route exists to handle (pane down or busy), and it could not write
// anywhere: the message was genuinely gone while the response read as safely-queued, with a
// raw Python traceback fragment in a client-facing JSON body. Found by test, 2026-09-30.
//
// Reusing messages.ts's resolveMsgStorePath() rather than computing a second answer here —
// that helper exists because this exact mistake was already made and fixed once, and its own
// comment says "Never the data dir (a fresh install has no code there)". Two sources for one
// fact is how they drift apart. cwd stays ORCHESTRA_DIR: msg_store resolves its DB from there.
export const MSG_STORE = resolveMsgStorePath(process.env, import.meta.url);
// #85: this hard-coded the legacy path, bypassing the one reader that knows where `orchestra
// init` actually writes the bearer. #84: the default dialled :9091 while a fresh orchestra.toml
// ships [gateway] port = 8890, so the API dialled a port nothing listens on.
const GATEWAY_TOKEN_FILE = gatewayTokenFile();
const GATEWAY_URL = gatewayUrl();  // lib/gateway-url.ts: env, then [gateway] in orchestra.toml

const IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'heic', 'heif', 'bmp', 'svg']);

/** `unknown`: the gateway typed the message but could not confirm it landed (502
 *  unverified_submit), or never answered in time. It may well have been delivered, so it is
 *  neither stored for a later delivery (that can deliver it twice) nor reported as not sent. */
export type SendState = 'delivered' | 'queued' | 'held' | 'unknown';

/** upload_id = the server-generated filename uploads.ts returned; name = the file's original name (display only). */
export interface Attachment { upload_id: string; name?: string }

export interface SendBody {
  text?: string;
  attachments?: Attachment[];
  client_caps?: string[];
  /** The human override for a composer-hold 409 ("Overwrite draft & send"). Passed to the gateway,
   *  whose force skips ONLY the composer gates, never the active-turn gate. */
  force?: boolean;
  /** The page the person is on as they send (pageContextLine). It reaches the agent with this turn, never as
   *  their words: the transcript reader strips it from the user's bubble. */
  page_context?: { path?: unknown; title?: unknown };
  /** The message these words answer (reply threads P1): the transcript line's uuid when the server named it, and the
   *  quote (one line). The words ALREADY carry the client's one-line quote header; the server adds none. Kept on the
   *  turn (lib/reply-to-store.ts) and stamped back onto the transcript item as `reply_to`. */
  reply_to?: { uuid?: unknown; excerpt?: unknown };
  /** The person's "now": Escape first when the seat is mid-turn and the last look is safe (the gateway decides
   *  whether this caller may interrupt at all). */
  interrupt?: boolean;
  /** "Clear it and send mine" (only with force:true): the gateway empties the agent's input box first and types the
   *  words only into a box that reads empty. `draft` is the box's text the person saw (the 409's composer_text): a box
   *  holding anything else is not touched. */
  clear_draft?: boolean;
  draft?: string;
}

// The quiet page line: one tag at the end of the text the agent receives. One line, so a pane delivery is not turned
// into a multi-line paste by it; the transcript reader (chat-transcript.ts stripPageContext) removes the whole tag.
/** The tag for a page, or '' when there is none. Path and title are the browser's: kept short, on one line, and
 *  without angle brackets, so they can neither close the tag nor read as markup. */
export function pageContextLine(ctx: SendBody['page_context']): string {
  if (!ctx || typeof ctx !== 'object') return '';
  const clean = (v: unknown, max: number) => (typeof v === 'string' ? v.replace(/[<>\r\n\t]+/g, ' ').replace(/\s+/g, ' ').trim().slice(0, max) : '');
  const path = clean(ctx.path, 200);
  const title = clean(ctx.title, 120);
  if (!path && !title) return '';
  const where = title && path ? `${title} (${path})` : title || path;
  return `<page-context>The person is looking at this page in the dashboard as they send this: ${where}. `
    + `Use it only if they ask about the page; do not mention it otherwise.</page-context>`;
}

// A message typed in an agent's chat while the operator is on a "voice"-mode call with it (services/arturo/agent_call.py):
// the agent is told the call is live and that the voice is itself (one tag, one line, hidden from the chat like the
// page line), and the call's relay is handed the words AT ONCE (typed.jsonl beside the seat's call marker) so the voice
// knows the moment they land, not when the agent gets round to them.
export const VOICE_CALL_LIVE_TAG = '<voice-call-live>The operator is on a live voice call with you right now. The voice '
  + 'on the call is you: it speaks for you, and it says your chat replies aloud in its own words. This message was typed '
  + 'in the chat during the call. Reply in text only with what is worth reading on screen; if it needs no written '
  + 'answer (a test, small talk, something the call already covered), react with `orchestra react 👍` instead of '
  + 'replying. Never say you cannot hear or speak: the call does.</voice-call-live>';
const CALL_MARK_FRESH_MS = 90_000;     // the relay touches the marker every 10 s; the supervisor's own staleness rule

/** A "voice"-mode call with this seat is live: its call marker is fresh and its switch is not "forced". */
export function voiceCallLive(seat: string, dataDir: string = ORCHESTRA_DIR, now = Date.now()): boolean {
  if (!/^[A-Za-z0-9_-]{1,80}$/.test(seat)) return false;
  try {
    const mark = join(dataDir, 'state', 'headless', seat, 'call');
    if (now - statSync(mark).mtimeMs > CALL_MARK_FRESH_MS) return false;
    const sw = JSON.parse(readFileSync(join(dataDir, 'state', 'agent-calls.json'), 'utf-8'));
    const row = sw?.seats?.[seat];
    return !!row && row.on === true && row.mode !== 'forced';
  } catch {
    return false;
  }
}

/** Hand the typed words to the live call's relay (it tails this file). Best effort: never the send. */
export function noteTypedOnCall(seat: string, text: string, dataDir: string = ORCHESTRA_DIR): void {
  try {
    const dir = join(dataDir, 'state', 'headless', seat);
    if (!existsSync(dir)) return;
    appendFileSync(join(dir, 'typed.jsonl'), JSON.stringify({ at: Date.now() / 1000, text }) + '\n');
  } catch { /* the call simply hears it later, from the agent's own log */ }
}

export interface GatewayInjectResult {
  httpStatus: number;
  ok: boolean;
  delivered?: boolean;
  held?: boolean;
  message_id?: string;
  reason?: string;
  state?: string;
  activity?: string;
  composer_text?: string;
  stranded?: { text?: string; age_s?: number };
  /** The /tmp file a long message was injected as (the agent's transcript shows a short banner
   *  naming it, not the words), so a client can match its own line by this exact token. */
  chip_dodge_pointer?: string;
  hold_failed?: string;
  unreachable?: boolean;
  /** No answer within the request timeout: the gateway may still have typed it. */
  timedOut?: boolean;
  error?: string;
  attempts?: number;
  /** The gateway's plain words for a refusal (shown to the person as written), e.g. a /compact refused. */
  detail?: string;
  /** The honest outcome of an accepted send. */
  outcome?: SendOutcome;
  /** Escape was sent and the words typed on the idle prompt that followed. */
  interrupted?: boolean;
  /** interrupt was asked for and there was no Escape, or the turn did not stop in time: the words went in as a
   *  steer (or onto an idle prompt), and this says why. */
  interrupt_failed?: string;
  /** On a held or refused answer: Escape WAS sent but the words were not typed. */
  escape_sent?: boolean;
  /** With escape_sent: whether the turn was seen to stop within the wait. */
  turn_stopped?: boolean;
  /** On a composer hold: whether this seat's input box can be cleared from here (clear_draft). */
  can_clear?: boolean;
  /** A clear_draft send: the text the gateway removed from the box. */
  cleared_draft?: string;
  /** A clear_draft refusal: the box could not be read (a menu open), so what it holds is unknown (never ''). */
  box_unreadable?: boolean;
}

/** What happened to an accepted send, as the gateway said it. */
export type SendOutcome = 'delivered-now' | 'delivered-steer' | 'interrupted' | 'held';
export const SEND_OUTCOMES: readonly SendOutcome[] = ['delivered-now', 'delivered-steer', 'interrupted', 'held'];
export const asOutcome = (v: unknown): SendOutcome | undefined => {
  if (v === undefined || v === null || v === '') return undefined;
  if ((SEND_OUTCOMES as readonly string[]).includes(String(v))) return v as SendOutcome;
  // A word neither side knows (a newer gateway, a typo) is dropped, but never silently.
  console.warn(`[agent-send] unknown gateway outcome dropped: ${JSON.stringify(v)}`);
  return undefined;
};

export interface MsgStoreSendResult {
  sent: boolean;
  id?: string;
  error?: string;
}

export interface AgentSendDeps {
  /** Check if an agent exists in the registry. */
  agentExists(agentId: string): boolean;
  /** True for a registry seat whose runtime is "service" (a proxy or daemon registered as a seat): nothing reads
   *  words there, so a send is refused. Optional: absent = no seat is a service. */
  isService?(agentId: string): boolean;
  /** agent id -> tmux session (registry.tmux_session, falls back to the id itself). */
  resolveSession(agentId: string): string;
  /** Calls watch_gateway.py POST /agent-message. Never throws — network/auth
   * failures come back as {unreachable:true}. */
  gatewayInject(session: string, text: string, force?: boolean, interrupt?: boolean,
    clear?: { draft?: string }): Promise<GatewayInjectResult>;
  /** Durable-first fallback: python3 msg_store.py send --body-file <tmp>. */
  msgStoreSend(params: { fromAgent: string; toAgent: string; body: string; reason: string }): Promise<MsgStoreSendResult>;
  /** A "voice"-mode call with this seat is live (voiceCallLive). Optional: absent = never. */
  voiceCallLive?(seat: string): boolean;
  /** The typed words, to the live call's relay at once (noteTypedOnCall). */
  noteTypedOnCall?(seat: string, text: string): void;
  /** Keep a send's reply_to on its turn (lib/reply-to-store.ts), at a 2xx only. Optional: absent = not kept. */
  recordReplyTo?(r: SentReply): void;
}

// ── real deps ────────────────────────────────────────────────────────────

function realAgentExists(agentId: string): boolean {
  return !!(getRegistry() as any)?.agents?.[agentId];
}

/** A proxy or daemon registered as a seat: runtime "service", run on this host, with no mailbox of its own. An
 *  EXTERNAL service (machine "external", or a contact inbox: a bot woken by its own webhook on fleet mail) does
 *  read words, so it is never one. The gateway's is_wordless_service is the same rule. */
export function isWordlessService(row: any): boolean {
  if (!row || typeof row !== 'object' || row.runtime !== 'service' || row.machine === 'external') return false;
  return !(row.contact && typeof row.contact === 'object' && row.contact.inbox);
}

function realIsService(agentId: string): boolean {
  return isWordlessService((getRegistry() as any)?.agents?.[agentId]);
}

/** The one refusal for a send to a service seat (the gateway's /agent-message answers the same words). */
export const SERVICE_SEAT_REFUSAL = "This is a service, not an agent: it can't read messages.";

function realResolveSession(agentId: string): string {
  const registry = getRegistry() as any;
  const agent = registry?.agents?.[agentId];
  if (agent) return (agent.tmux_session as string) || agentId;
  if (agentId.startsWith('unregistered:')) return agentId.replace('unregistered:', '');
  return agentId;
}

/** POST /agent-message on the watch gateway. Never throws: network/auth failures come back as {unreachable:true}.
 *  `hold` (default true, the web send) sends accepts:['held'], so the gateway may keep what it cannot type now for the
 *  next boundary (a held_message row). The reaction wake passes hold:false: a busy pane answers 409 and NOTHING is
 *  stored (spec "Agent wake": no force, no store). `actor` is the X-Actor header. */
export async function postAgentMessage(session: string, text: string,
  opts: { force?: boolean; hold?: boolean; actor?: string; interrupt?: boolean; clear?: { draft?: string } } = {}):
  Promise<GatewayInjectResult> {
  const { force = false, hold = true, actor = 'operator:web', interrupt = false, clear } = opts;
  let token = '';
  try { token = readFileSync(GATEWAY_TOKEN_FILE, 'utf-8').trim(); } catch { /* no token provisioned */ }
  if (!token) return { httpStatus: 0, ok: false, unreachable: true, error: 'gateway token unavailable' };
  try {
    const resp = await fetch(`${GATEWAY_URL}/agent-message`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json',
        // operator:web = a person typed this (the web chat): the gateway counts it as the operator's own message.
        'X-Actor': actor },
      // accepts:['held'] lets the gateway durable-hold the cases it must — a menu or
      // permission prompt on screen, or a pane that is not running — rather than 409-ing
      // them back to us. It no longer holds a plain mid-turn 'working' seat: that injects.
      // interrupt:true = the person's "now": the gateway sends Escape first when the seat is mid-turn and the last
      // look is safe, then types; absent = today's queued steer. Only a person's surface may ask (the gateway checks).
      body: JSON.stringify({ session, text, ...(hold ? { accepts: ['held'] } : {}), ...(force ? { force: true } : {}),
                             ...(interrupt ? { interrupt: true } : {}),
                             // clear_draft rides only with force (the gateway refuses it alone)
                             ...(force && clear ? { clear_draft: true, ...(typeof clear.draft === 'string' ? { draft: clear.draft } : {}) } : {}) }),
      signal: AbortSignal.timeout(25000),
    });
    const body: any = await resp.json().catch(() => ({}));
    return {
      httpStatus: resp.status,
      ok: !!body.ok,
      delivered: !!body.delivered,
      held: !!body.held,
      message_id: body.message_id,
      reason: body.reason,
      state: body.state,
      activity: body.activity,
      composer_text: body.composer_text,
      stranded: body.stranded,
      chip_dodge_pointer: typeof body.chip_dodge_pointer === 'string' ? body.chip_dodge_pointer : undefined,
      hold_failed: body.hold_failed,
      error: body.error,
      attempts: body.attempts,
      detail: typeof body.detail === 'string' ? body.detail : undefined,
      outcome: asOutcome(body.outcome),
      interrupted: body.interrupted === true ? true : undefined,
      interrupt_failed: typeof body.interrupt_failed === 'string' ? body.interrupt_failed : undefined,
      escape_sent: body.escape_sent === true ? true : undefined,
      turn_stopped: body.escape_sent === true ? body.turn_stopped === true : undefined,
      can_clear: typeof body.can_clear === 'boolean' ? body.can_clear : undefined,
      cleared_draft: typeof body.cleared_draft === 'string' ? body.cleared_draft : undefined,
      box_unreadable: body.box_unreadable === true ? true : undefined,
    };
  } catch (err: any) {
    const timedOut = err?.name === 'TimeoutError' || err?.name === 'AbortError';
    return { httpStatus: 0, ok: false, unreachable: !timedOut, timedOut, error: err?.message || 'gateway unreachable' };
  }
}

/** The web send's gateway call: held accepted, force only when the person asked for it. Body unchanged from before
 *  postAgentMessage existed ({session, text, accepts} or {session, text, accepts, force:true}). */
function realGatewayInject(session: string, text: string, force = false, interrupt = false,
  clear?: { draft?: string }): Promise<GatewayInjectResult> {
  return postAgentMessage(session, text, { force, interrupt, ...(clear ? { clear } : {}) });
}

async function realMsgStoreSend(params: { fromAgent: string; toAgent: string; body: string; reason: string }): Promise<MsgStoreSendResult> {
  // File-sourced body (msg_store.py --body-file): an inline --body arg is the
  // documented mangling hazard (backticks/shell metachars silently corrupting
  // a DELIVERED body) — every send from this route goes through a temp file,
  // never inline interpolation.
  let dir: string | null = null;
  try {
    dir = mkdtempSync(join(tmpdir(), 'agent-send-'));
    const bodyFile = join(dir, 'body.txt');
    writeFileSync(bodyFile, params.body, 'utf-8');
    const out = execFileSync('python3', [
      MSG_STORE, 'send',
      '--from', params.fromAgent,
      '--to', params.toAgent,
      '--type', 'held_message',
      '--priority', 'high',
      '--source', 'web_ui',
      '--body-file', bodyFile,
      '--reason', params.reason,
    ], { encoding: 'utf-8', timeout: 10000, cwd: ORCHESTRA_DIR });
    const parsed = JSON.parse(out);
    if (parsed.sent) return { sent: true, id: parsed.id };
    return { sent: false, error: parsed.error || 'msg_store refused the send' };
  } catch (err: any) {
    return { sent: false, error: err?.message || 'msg_store send failed' };
  } finally {
    if (dir) { try { rmSync(dir, { recursive: true, force: true }); } catch { /* best-effort cleanup */ } }
  }
}

export const defaultAgentSendDeps: AgentSendDeps = {
  agentExists: realAgentExists,
  isService: realIsService,
  resolveSession: realResolveSession,
  gatewayInject: realGatewayInject,
  msgStoreSend: realMsgStoreSend,
  voiceCallLive: (seat) => voiceCallLive(seat),
  noteTypedOnCall: (seat, text) => noteTypedOnCall(seat, text),
  recordReplyTo: (r) => replyToStore().record(r),
};

// ── capability gate (D5) ─────────────────────────────────────────────────

/** The client's capabilities: body client_caps and the X-Client-Capabilities header, lower-cased. */
function clientCaps(req: Request): Set<string> {
  const bodyCaps: string[] = Array.isArray((req.body as SendBody)?.client_caps) ? (req.body as SendBody).client_caps! : [];
  const headerRaw = (req.headers?.['x-client-capabilities'] as string) || '';
  const headerCaps = headerRaw.split(/[,\s]+/).map((t) => t.trim().toLowerCase()).filter(Boolean);
  return new Set([...bodyCaps.map((c) => String(c).toLowerCase()), ...headerCaps]);
}

export function clientWantsSendStates(req: Request): boolean {
  return clientCaps(req).has('send-states');
}

/** The client renders a 202 {state:'accepted'} as a Queued bubble (dashboard r65+). Without it a named send still
 *  goes through the ledger but waits for the real answer: today's client reads an unknown 2xx as "Not sent." */
export function clientAcceptsAccepted(req: Request): boolean {
  return clientCaps(req).has('send-accepted');
}

// ── message text (marker grammar) ───────────────────────────────────────

/** The filename uploads.ts generates: `<unix-seconds>_<base36>.<ext>`. Anything else is refused:
 *  an upload_id like ../../.ssh/id_ed25519 became a [FILE: <abs path>] marker the agent then read. */
export const SAFE_UPLOAD_ID = /^[0-9]{1,12}_[a-z0-9]{1,16}\.[a-z0-9]{1,8}$/i;

export function badUploadId(attachments: Attachment[] | undefined): string | null {
  for (const a of attachments || []) {
    if (a && a.upload_id && !SAFE_UPLOAD_ID.test(String(a.upload_id))) return String(a.upload_id);
  }
  return null;
}

/** The file's size in bytes, or null when it cannot be read. */
export type SizeOf = (absPath: string) => number | null;

const realSizeOf: SizeOf = (absPath) => {
  try { return statSync(absPath).size; } catch { return null; }
};

/** The phone's and Mac's size label: "512 B", "103 KB", "1.8 MB". */
export function humanSize(n: number): string {
  if (n >= 1_048_576) return `${(n / 1_048_576).toFixed(1)} MB`;
  if (n >= 1024) return `${Math.floor(n / 1024)} KB`;
  return `${n} B`;
}

/** An attachment with its original name is delivered as the shared line the phone and Mac write and read
 *  (SPEC_ios-attach §B.3): `[attached: "<name>" <abs-path> (<ext>, <size>)]`, one per line after the text, so the
 *  agent and every chat show the name the operator picked, not the server's ts_hash file name. Without a usable
 *  name (an older client) or a size, the legacy leading `[IMAGE: path]` / `[FILE: path]` marker is kept. */
export function buildMessageText(text: string, attachments: Attachment[] | undefined, sizeOf: SizeOf = realSizeOf): string {
  const trimmed = (text || '').trim();
  if (!attachments || attachments.length === 0) return trimmed;
  const leading: string[] = [];
  const lines: string[] = [];
  for (const a of attachments) {
    if (!a || !a.upload_id || !SAFE_UPLOAD_ID.test(String(a.upload_id))) continue;
    const ext = (a.upload_id.split('.').pop() || '').toLowerCase();
    const absPath = join(UPLOADS_DIR, a.upload_id);
    const name = typeof a.name === 'string' ? sanitizeDisplayName(a.name) : '';
    const size = name ? sizeOf(absPath) : null;
    if (name && size !== null) lines.push(`[attached: "${name}" ${absPath} (${ext}, ${humanSize(size)})]`);
    else leading.push(`[${IMAGE_EXTS.has(ext) ? 'IMAGE' : 'FILE'}: ${absPath}]`);
  }
  const head = [...leading, trimmed].filter(Boolean).join(' ');
  // Words that start with "/" never lead: a CLI reads a leading slash as a command (the legacy marker in front used to
  // prevent that), so the [attached:] lines go first there.
  const parts = head.startsWith('/') ? [...lines, head] : [head, ...lines];
  return parts.filter(Boolean).join('\n');
}

// ── the handler (exported standalone so tests can drive it with fake req/res,
// no server/supertest needed — same pattern as unified-approvals.menu.test.ts) ──

export async function handleAgentSend(deps: AgentSendDeps, req: Request, res: Response): Promise<void> {
  const agentId = String(req.params.id || '').trim();
  const body: SendBody = req.body || {};
  const text = String(body.text || '').trim();
  const capable = clientWantsSendStates(req);

  if (!agentId || (!text && !(body.attachments && body.attachments.length))) {
    const err = 'agent id and (text or attachments) required';
    res.status(400).json(capable ? { error: err } : { ok: false, error: err });
    return;
  }

  if (badUploadId(body.attachments) !== null) {
    const err = 'bad upload_id';
    res.status(400).json(capable ? { error: err } : { ok: false, error: err });
    return;
  }

  // "Clear it and send mine" empties the agent's box only of the text the person saw: without that text, refused.
  if (body.force === true && body.clear_draft === true && typeof body.draft !== 'string') {
    const err = 'clear_draft needs draft (the input box text you saw)';
    res.status(400).json(capable ? { error: err } : { ok: false, error: err });
    return;
  }

  if (!deps.agentExists(agentId)) {
    res.status(404).json({ ok: false, error: 'unknown agent', agent: agentId });
    return;
  }

  // A service seat never reads words: refused before the gateway, so nothing is typed and the durable fallback
  // below never parks the text in a mailbox nobody reads (gm msg_99e0f9fd).
  if (deps.isService?.(agentId)) {
    res.status(403).json({ ok: false, delivered: false, reason: 'service_seat', error: SERVICE_SEAT_REFUSAL, agent: agentId });
    return;
  }

  // from_agent decides who a message in every seat's inbox APPEARS TO BE FROM. Taking it
  // from a raw client header let any local caller post instructions attributed to gm — the
  // worst half of the 2026-09-29 finding, because seats act on gm's mail. Now it comes from
  // the principal: the configured operator when no proxy vouches for anyone, the
  // proxy-asserted user when one does. Never attacker-chosen.
  const fromAgent = actingAgent(req);
  if (!fromAgent) {
    res.status(401).json({ ok: false, error: 'unauthenticated' });
    return;
  }
  const session = deps.resolveSession(agentId);
  const messageText = buildMessageText(text, body.attachments);
  // What the agent receives: the person's words, then the quiet page line. Everything shown or stored for later
  // (sent_text, the durable fallback) is the words alone: a page that was open then is not the page later.
  // Never on a slash command: the CLI and the gateway read a command as the whole message (a person's /compact is
  // matched exactly), so a trailing tag would turn it into words.
  const context = messageText.startsWith('/') ? '' : pageContextLine(body.page_context);
  const onCall = !messageText.startsWith('/') && !!deps.voiceCallLive?.(agentId);
  if (onCall) {
    // the voice hears of it now, before delivery: the typed words, and what came with them (never a file's path)
    const n = body.attachments?.length ?? 0;
    const withFiles = n ? ` (with ${n} attachment${n > 1 ? 's' : ''})` : '';
    deps.noteTypedOnCall?.(agentId, `${text}${withFiles}`.trim());
  }
  const tags = [context, onCall ? VOICE_CALL_LIVE_TAG : ''].filter(Boolean).join(' ');
  const deliveredText = tags ? `${messageText} ${tags}` : messageText;
  // reply_to (reply threads P1): validated here, never part of what the agent receives (the words already carry the
  // client's quote header), kept on the turn at a 2xx so the transcript item can be stamped with it. Fail-open: a
  // store that cannot be written never fails the send.
  const replyTo: ReplyTo | undefined = validateReplyTo(body.reply_to);
  const keepReplyTo = (message_id?: string) => {
    if (!replyTo || !deps.recordReplyTo) return;
    try { deps.recordReplyTo({ agent: agentId, sent_text: messageText, reply_to: replyTo, ...(message_id ? { message_id } : {}), ts: new Date().toISOString() }); }
    catch (err) { console.error('[agent-send] reply_to not kept:', (err as any)?.message || err); }
  };

  // force: the route's own contract (header: "a client can re-POST with force:true") was never
  // honoured. It was dropped here, so "Overwrite draft & send" got the same 409 forever (review of #198).
  // Only an explicit boolean true counts.
  // interrupt: the person's "now" (body interrupt:true or ?interrupt=1). Only an explicit boolean true or the
  // literal "1" counts; the gateway decides whether this caller may interrupt at all.
  const qi = (req.query as any)?.interrupt;
  const interrupt = body.interrupt === true || String((Array.isArray(qi) ? qi[0] : qi) ?? '').trim() === '1';
  // clear_draft: only an explicit boolean true together with force:true, and always with the box text the person saw
  // (`draft`, a string; checked at the top: a clear without it is a 400, never a blind clear).
  const clear = body.force === true && body.clear_draft === true ? { draft: body.draft as string } : undefined;
  const gw = clear
    ? await deps.gatewayInject(session, deliveredText, true, interrupt, clear)
    : await deps.gatewayInject(session, deliveredText, body.force === true, interrupt);

  const shape = (state: SendState, extra: Record<string, unknown> = {}) =>
    capable ? { state, ...extra } : { ok: state === 'delivered' || state === 'queued' || state === 'held', ...extra };
  // sent_text: the exact text that went to the agent, attachment markers included, so the
  // client's pending bubble matches the transcript row on the same words the agent received.
  const pointer = {
    sent_text: messageText,
    ...(gw.chip_dodge_pointer ? { chip_dodge_pointer: gw.chip_dodge_pointer } : {}),
  };
  // The honest outcome, as the gateway said it (delivered-now | delivered-steer | interrupted | held), and the
  // interrupt facts when they apply. A client keys its bubble on `outcome`; `state` + `agent_state` stay for the
  // clients that already read them.
  const outcome = {
    ...(gw.outcome ? { outcome: gw.outcome } : {}),
    ...(gw.interrupted ? { interrupted: true } : {}),
    ...(gw.interrupt_failed ? { interrupt_failed: gw.interrupt_failed } : {}),
    ...(gw.escape_sent ? { escape_sent: true, turn_stopped: gw.turn_stopped === true } : {}),
    // what a "Clear it and send mine" removed from the agent's box
    ...(typeof gw.cleared_draft === 'string' ? { cleared: gw.cleared_draft } : {}),
  };

  // Delivered — the parser-confirmed submit landed. agent_state says whether the agent was
  // mid-turn (the CLI then holds it in its input queue until the turn ends), for the "queued" chip.
  if (gw.ok && gw.delivered) {
    // message_id only on delivered-steer (the words sit in the CLI's queue): the id POST /:id/send-now takes. Additive.
    const steerId = gw.outcome === 'delivered-steer' && typeof gw.message_id === 'string' && STEER_ID.test(gw.message_id)
      ? gw.message_id : undefined;
    keepReplyTo();
    res.status(200).json(shape('delivered', { session, attempts: gw.attempts, agent_state: gw.state, ...pointer, ...outcome,
                                              ...(steerId ? { message_id: steerId } : {}) }));
    return;
  }

  // Unknown — the keys were typed and Enter pressed, but the gateway could not confirm the submit
  // from the screen (502 unverified_submit), or it never answered. The agent may well have it, so
  // this is NOT stored for a later delivery: the store would deliver it a second time. The client
  // checks the transcript and says "delivered" or "couldn't confirm"; it never says "not sent".
  if ((gw.httpStatus === 502 && gw.reason === 'unverified_submit') || gw.timedOut) {
    const reason = gw.timedOut ? 'gateway_timeout' : 'unverified_submit';
    // An Escape that went before the unconfirmed Enter is still a fact the person should see.
    const esc = gw.escape_sent ? { escape_sent: true, turn_stopped: gw.turn_stopped === true } : {};
    // ...and so is a "Clear it and send mine" that emptied the box before the words went in.
    const cleared = typeof gw.cleared_draft === 'string' ? { cleared: gw.cleared_draft } : {};
    res.status(502).json(capable
      ? { state: 'unknown', reason, ...pointer, ...esc, ...cleared }
      : { ok: false, delivery: 'unknown', reason, ...pointer, ...esc, ...cleared });
    return;
  }

  // Gateway durable-held it (accepts:['held']). NOT a plain mid-turn seat any more — those
  // inject — but a pane that genuinely cannot take a keystroke right now.
  if (gw.ok && gw.held) {
    keepReplyTo(typeof gw.message_id === 'string' ? gw.message_id : undefined);
    res.status(200).json(shape('held', { message_id: gw.message_id, reason: 'busy_working',
                                         outcome: 'held', ...(gw.escape_sent ? { escape_sent: true, turn_stopped: gw.turn_stopped === true } : {}),
                                         ...(typeof gw.cleared_draft === 'string' ? { cleared: gw.cleared_draft } : {}),
                                         ...pointer }));
    return;
  }

  // D4 — composer-hold: the operator's own unsubmitted typed text, or a stranded
  // composer. NEVER queue on top of this; echo the payload for a force retry. A clear_draft the gateway could not
  // verify (reason clear_unverified: nothing typed) answers the same way, with what the box still holds.
  if (gw.composer_text || gw.stranded || gw.reason === 'clear_unverified') {
    const legacy = {
      busy: true,
      reason: gw.reason,
      state: gw.state,
      activity: gw.activity,
      composer_text: gw.composer_text,
      stranded: gw.stranded,
      // The box could not be read (a menu open): what it holds is unknown, never read as empty.
      ...(gw.box_unreadable ? { box_unreadable: true } : {}),
      // "Clear it and send mine" is offered only when the gateway says this seat's box can be cleared.
      can_clear: gw.can_clear === true,
      // A refusal after the box WAS emptied (a menu opened before the words): the person sees what went.
      ...(typeof gw.cleared_draft === 'string' ? { cleared: gw.cleared_draft } : {}),
      // An interrupt whose look after Escape found text: Escape went, nothing was typed.
      ...(gw.escape_sent ? { escape_sent: true, turn_stopped: gw.turn_stopped === true } : {}),
    };
    res.status(409).json({
      ...legacy,
      payload: { text, attachments: body.attachments, client_caps: body.client_caps,
                 ...(body.page_context ? { page_context: body.page_context } : {}) },
    });
    return;
  }

  // A person's /compact the gateway refused (compacting isn't turned on for this agent, or its runtime can't): the
  // answer, not mail. It is never stored for later delivery: as mail the seat would receive "/compact" as text and
  // answer it. The gateway's own words go back to be shown as written.
  // The gateway's own service-seat refusal (its registry read and ours can differ for a moment): the answer,
  // never mail nobody reads.
  if (gw.reason === 'service_seat') {
    res.status(403).json({ ok: false, delivered: false, reason: 'service_seat', error: SERVICE_SEAT_REFUSAL, agent: agentId });
    return;
  }

  if (gw.reason === 'compact_refused') {
    res.status(409).json({ ok: false, reason: 'compact_refused', detail: gw.detail || "This agent can't compact right now." });
    return;
  }

  // Everything else that isn't a clean delivery: durable-first to msg_store
  // (D1/D2/D3 — never drop, never dead-end). A visible prompt/menu
  // (`state === 'waiting'`, i.e. waiting_permission) is reported as `held`
  // (explicitly blocked on the prompt); anything else durable-writes as
  // ordinary `queued` backlog.
  const isMenuOrPrompt = gw.state === 'waiting';
  const reason = gw.unreachable
    ? `gateway unreachable (${gw.error || 'no response'}) — durable-first per B1/D1`
    : `pane busy (${gw.reason || gw.state || 'unknown'}) — durable-first per B1/D1`;

  const write = await deps.msgStoreSend({ fromAgent, toAgent: session, body: messageText, reason });

  if (!write.sent) {
    // Never lie about delivery on a failed durable write either.
    //
    // The real error is an execFileSync message: it carries the whole argv —
    // the msg_store.py path, --from/--to, and the mkdtemp body-file path. That
    // is server-side detail and it goes to the log, not to the browser. The
    // client gets a fixed string it can show verbatim.
    console.error('[agent-send] durable write failed:', write.error || 'unknown error');
    const err = 'Could not store the message — it was not delivered.';
    res.status(502).json(capable
      ? { state: 'held', reason: 'durable_write_failed', error: err }
      : { ok: false, error: err });
    return;
  }

  const state: SendState = isMenuOrPrompt ? 'held' : 'queued';
  keepReplyTo(write.id);
  res.status(200).json(shape(state, {
    message_id: write.id,
    outcome: 'held',
    // An interrupt refusal the gateway could not hold (a stranded chip after Escape): the Escape still went.
    ...(gw.escape_sent ? { escape_sent: true, turn_stopped: gw.turn_stopped === true } : {}),
    // A clear that emptied the box before a later step failed (journal, keys): the words are stored, the box is empty.
    ...(typeof gw.cleared_draft === 'string' ? { cleared: gw.cleared_draft } : {}),
    sent_text: messageText,
    reason: isMenuOrPrompt
      ? 'agent pane is showing a menu/permission prompt'
      : (gw.unreachable ? 'gateway unreachable' : (gw.reason || 'agent busy')),
  }));
}

// ── send-now: a queued message, submitted at once ───────────────────────

/** The id the gateway mints for a delivered-steer send (scripts/steered_sends.py). */
export const STEER_ID = /^stq_[0-9a-f]{16}$/;
export type SendNowOutcome = 'delivered-now' | 'already-sent' | 'not-queued';
export const SEND_NOW_OUTCOMES: readonly SendNowOutcome[] = ['delivered-now', 'already-sent', 'not-queued'];
/** What submitting the queue did to the step that was running (measured on Claude Code 2.1.284): a running command
 *  moved to the background, a reply being written cut short, nothing, or the transcript did not say. */
export type StepEnded = 'none' | 'backgrounded' | 'truncated' | 'unknown';
const STEP_ENDED: readonly StepEnded[] = ['none', 'backgrounded', 'truncated', 'unknown'];

export interface GatewaySendNowResult {
  httpStatus: number;
  body: Record<string, any>;
  /** The request never reached the gateway (no token, or the connection was refused): nothing was sent. */
  unreachable?: boolean;
  /** The request went and no answer came back (a timeout, a reset): the gateway may have sent the keys. */
  maybeSent?: boolean;
}

export interface AgentSendNowDeps {
  agentExists(agentId: string): boolean;
  resolveSession(agentId: string): string;
  /** POST /agent-send-now on the watch gateway. Never throws. */
  gatewaySendNow(session: string, messageId: string): Promise<GatewaySendNowResult>;
  /** POST /deliver-now on the watch gateway for one held msg_ id (lib/deliverNow.ts): a named send that became mail. */
  deliverNow?(session: string, messageId: string, by?: string): Promise<{ status: number; body: any }>;
}

export async function postAgentSendNow(session: string, messageId: string,
  opts: { tokenFile?: () => string } = {}): Promise<GatewaySendNowResult> {
  let token = '';
  try { token = (opts.tokenFile ? opts.tokenFile() : readFileSync(GATEWAY_TOKEN_FILE, 'utf-8')).trim(); } catch { /* no token provisioned */ }
  if (!token) return { httpStatus: 0, body: {}, unreachable: true };
  try {
    const resp = await fetch(`${GATEWAY_URL}/agent-send-now`, {
      method: 'POST',
      // operator:web: a person pressed it in the web chat (the gateway refuses anything that is not a person's surface)
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json', 'X-Actor': 'operator:web' },
      body: JSON.stringify({ session, message_id: messageId }),
      // the gateway waits up to ~8 s for the pane lock, then up to 5 s for the transcript to show the message leave
      signal: AbortSignal.timeout(20000),
    });
    const body: any = await resp.json().catch(() => ({}));
    return { httpStatus: resp.status, body: body && typeof body === 'object' ? body : {} };
  } catch (err: any) {
    // Only a refused connection proves the request never arrived. A timeout or a reset (a gateway restarting inside
    // its window) may come after the keys went.
    const code = err?.cause?.code || err?.code;
    if (code === 'ECONNREFUSED') return { httpStatus: 0, body: {}, unreachable: true };
    return { httpStatus: 0, body: {}, maybeSent: true };
  }
}

export const defaultAgentSendNowDeps: AgentSendNowDeps = {
  agentExists: realAgentExists,
  resolveSession: realResolveSession,
  gatewaySendNow: postAgentSendNow,
  deliverNow: (session, messageId, by) => gatewayDeliverNow(defaultDeliverNowDeps(), session, by ? String(by).slice(0, 48) : undefined, messageId),
};

const SEND_NOW_WORDS = {
  badId: 'A message_id from a queued send (delivered-steer) is required.',
  unreachable: "The agent's gateway could not be reached; nothing was sent.",
  unknown: 'Send-now may have gone through, but it could not be confirmed. It will not be retried.',
  refused: 'Send-now was refused; nothing was sent.',
  failed: 'Send-now failed; nothing was sent.',
};
const sentence = (v: unknown, fallback: string) => (typeof v === 'string' && v.trim() ? v.trim().slice(0, 400) : fallback);

/** POST /api/agents/:id/send-now {message_id} -> the CLI's own send-now for a message it already holds in its queue.
 *  200 {outcome: delivered-now | already-sent | not-queued, session, message_id, step_ended?, also_submitted? (the
 *  other queued ids that went with it: the chord submits the whole queue), also_submitted_kinds?};
 *  404 {outcome:"unknown-id"} for an id the gateway does not know;
 *  409 {outcome:"refused", reason, error} when the pane is not safe, 423 the same shape when someone is at the pane (draft-in-composer, terminal-attached); 501 {outcome:"unsupported"} for a runtime with no such key; 502 {state:"unknown"} when the keys
 *  went and the leaving was not seen (never retried). Who asked is the principal (actingAgent); the body is the id only. */
export async function handleAgentSendNow(deps: AgentSendNowDeps, req: Request, res: Response): Promise<void> {
  const agentId = String(req.params.id || '').trim();
  const messageId = String((req.body || {}).message_id ?? '').trim();
  if (!agentId || !STEER_ID.test(messageId)) {
    res.status(400).json({ error: SEND_NOW_WORDS.badId });
    return;
  }
  if (!deps.agentExists(agentId)) {
    res.status(404).json({ ok: false, error: 'unknown agent', agent: agentId });
    return;
  }
  if (!actingAgent(req)) {
    res.status(401).json({ ok: false, error: 'unauthenticated' });
    return;
  }
  const session = deps.resolveSession(agentId);
  const gw = await deps.gatewaySendNow(session, messageId);
  const b = gw.body || {};
  if (gw.maybeSent) {
    res.status(502).json({ state: 'unknown', outcome: 'unknown', session, message_id: messageId, error: SEND_NOW_WORDS.unknown });
    return;
  }
  if (gw.unreachable) {
    res.status(502).json({ outcome: 'refused', reason: 'gateway-unreachable', session, error: SEND_NOW_WORDS.unreachable });
    return;
  }
  if (gw.httpStatus === 200 && (SEND_NOW_OUTCOMES as readonly string[]).includes(String(b.outcome))) {
    const delivered = b.outcome === 'delivered-now';
    res.status(200).json({
      outcome: b.outcome, session, message_id: messageId,
      ...(delivered ? {
        step_ended: (STEP_ENDED as readonly string[]).includes(String(b.step_ended)) ? b.step_ended : 'unknown',
        // Every other queued message goes with the chord (Shaw 2026-11-28): the ids that went, and the kinds of queued
        // items with no id (another agent's mail, a task notification).
        also_submitted: Array.isArray(b.also_submitted)
          ? b.also_submitted.filter((k: unknown) => typeof k === 'string' && STEER_ID.test(k)) : [],
        also_submitted_kinds: Array.isArray(b.also_submitted_kinds)
          ? b.also_submitted_kinds.filter((k: unknown) => typeof k === 'string').map((k: string) => k.slice(0, 40)) : [],
      } : {}),
    });
    return;
  }
  if (gw.httpStatus === 502 && b.state === 'unknown') {
    res.status(502).json({ state: 'unknown', outcome: 'unknown', session, message_id: messageId, error: sentence(b.error, SEND_NOW_WORDS.unknown) });
    return;
  }
  // 423 = someone is at the pane (a draft in the composer, an attached terminal): its own status, never 409, which the
  // dashboard reads elsewhere as "already answered".
  if (gw.httpStatus === 409 || gw.httpStatus === 423 || gw.httpStatus === 403 || (gw.httpStatus === 502 && b.outcome === 'refused')) {
    res.status(gw.httpStatus).json({
      outcome: 'refused', reason: typeof b.reason === 'string' ? b.reason : 'refused', session,
      error: sentence(b.error, SEND_NOW_WORDS.refused),
    });
    return;
  }
  if (gw.httpStatus === 501) {
    res.status(501).json({ outcome: 'unsupported', session, error: sentence(b.error, "This agent has no send-now key.") });
    return;
  }
  if (gw.httpStatus === 404 && b.outcome === 'unknown-id') {
    res.status(404).json({ outcome: 'unknown-id', session, message_id: messageId,
                           error: sentence(b.error, 'That message is not known here; nothing was sent.') });
    return;
  }
  if (gw.httpStatus === 404) {
    res.status(404).json({ ok: false, error: 'agent not running', agent: agentId });
    return;
  }
  // Any other 5xx (a gateway that failed mid-request): the keys may have gone, so unknown, never "nothing was sent".
  if (gw.httpStatus >= 500) {
    console.error(`[agent-send] send-now: gateway answered ${gw.httpStatus}; reported as unknown`);
    res.status(502).json({ state: 'unknown', outcome: 'unknown', session, message_id: messageId, error: SEND_NOW_WORDS.unknown });
    return;
  }
  // A 2xx with no outcome the API knows (an unreadable or truncated body): the keys may have gone, so unknown.
  if (gw.httpStatus >= 200 && gw.httpStatus < 300) {
    console.error(`[agent-send] send-now: gateway answered ${gw.httpStatus} with no known outcome; reported as unknown`);
    res.status(502).json({ state: 'unknown', outcome: 'unknown', session, message_id: messageId, error: SEND_NOW_WORDS.unknown });
    return;
  }
  // A 4xx nobody expected (400, 401): refused before anything was pressed. Said once, never the gateway's raw body.
  console.error(`[agent-send] send-now: unexpected gateway answer ${gw.httpStatus}`);
  res.status(502).json({ outcome: 'refused', reason: 'gateway-error', session, error: SEND_NOW_WORDS.failed });
}

// ── named sends: written first, answered at once, never typed twice (lib/send-ledger.ts) ──────────────────────────

/** How long a named send waits for the inject before answering 202 `accepted`. A quick inject still answers with its
 *  real outcome; a slow one (pane lock, a busy host) no longer holds the client past its own timeout. */
export const ACCEPT_WAIT_MS = 1500;

export interface SendLedgerDeps {
  ledger(): Pick<SendLedger, 'claim' | 'finish' | 'get'> & Partial<Pick<SendLedger, 'findByMessageId'>>;
  publish?(ev: SendEvent): void;
  acceptWaitMs?: number;
  /** A parked send's mail row (msg_store): {status, delivered_at}, or null. May throw; the status then stays as stored. */
  messageDelivery?(agent: string, messageId: string): { status: string; delivered_at: string | null } | null;
  /** When a queued (delivered-steer) message went into the agent, epoch s, or null when it has not (or nobody can
   *  say): the gateway's GET /agent-message-state. Never throws. */
  steerSentAt?(agent: string, messageId: string): Promise<number | null>;
}

/** GET /agent-message-state on the watch gateway: the steered-sends ledger's word on one queued message. */
export async function getSteerSentAt(session: string, messageId: string,
  opts: { tokenFile?: () => string } = {}): Promise<number | null> {
  let token = '';
  try { token = (opts.tokenFile ? opts.tokenFile() : readFileSync(GATEWAY_TOKEN_FILE, 'utf-8')).trim(); } catch { /* none */ }
  if (!token) return null;
  try {
    const q = new URLSearchParams({ session, message_id: messageId });
    const resp = await fetch(`${GATEWAY_URL}/agent-message-state?${q}`, {
      headers: { Authorization: `Bearer ${token}` }, signal: AbortSignal.timeout(3000),
    });
    const body: any = resp.ok ? await resp.json().catch(() => null) : null;
    return body?.state === 'sent' && typeof body.sent_at === 'number' && Number.isFinite(body.sent_at) ? body.sent_at : null;
  } catch { return null; }
}

export const defaultSendLedgerDeps: SendLedgerDeps = {
  ledger: () => sendLedger(),
  publish: (ev) => broadcastSend(ev),
  messageDelivery: (_agent, messageId) =>
    readMessageDelivery(join(process.env.ORCHESTRA_DIR || loadConfig().dataDir, 'state', 'tasks.db'), messageId),
  steerSentAt: (agent, messageId) => getSteerSentAt(realResolveSession(agent), messageId),
};

// ── a queued send went into the agent: its Queued chip goes everywhere (gm msg_87f564c9) ───────────────────────────
// The gateway watches each seat's transcript for a queued (delivered-steer) message leaving the queue by being sent and
// reports it on /agents (steer_delivered). The status-stream poll hands each new one here once; a named send that
// carries that message_id goes out as a `send` event with message_id + delivered_at. The ledger row is never rewritten:
// GET /:id/send/:sendId reads the delivery from steerDelivered, or asks the gateway once (a restarted API forgot it).

/** message_id -> when it went (epoch s). Capped; the gateway's own ledger is the durable record. */
const steerDelivered = new Map<string, number>();
const STEER_DELIVERED_MAX = 2000;

function rememberSteerDelivered(messageId: string, at: number): void {
  steerDelivered.delete(messageId);
  steerDelivered.set(messageId, at);
  while (steerDelivered.size > STEER_DELIVERED_MAX) steerDelivered.delete(steerDelivered.keys().next().value as string);
}

/** One queued message went: remember it and publish the named send that carries it (none: nothing to publish). */
export function handleSteerDelivered(ld: SendLedgerDeps, messageId: string, at: number): void {
  if (!STEER_ID.test(messageId) || !Number.isFinite(at)) return;
  rememberSteerDelivered(messageId, at);
  let e: SendLedgerEntry | null = null;
  try { e = ld.ledger().findByMessageId?.(messageId) ?? null; } catch { return; }
  if (!e || (e.result as any)?.outcome !== 'delivered-steer') return;
  try {
    ld.publish?.({ seat: e.agent, client_send_id: e.client_send_id, state: 'delivered', message_id: messageId,
                   delivered_at: new Date(at * 1000).toISOString(), ts: new Date().toISOString() });
  } catch { /* a stream hiccup: the GET has it */ }
}

/** Tests only. */
export function resetSteerDelivered(): void { steerDelivered.clear(); }

onSteerDelivered((_session, messageId, at) => handleSteerDelivered(defaultSendLedgerDeps, messageId, at));

const DELIVERED_MAIL = new Set(['delivered', 'acknowledged']);

/** A parked send (queued/held, answered with a msg_store id) whose mail row was delivered since: gm msg_40aa99c8
 *  (12-04), a send parked during a gateway restart was delivered 3.5 s later by the send-time path and still read
 *  "queued" here. Only the reported state moves; the ledger row keeps the route's answer. */
function deliveredSince(ld: SendLedgerDeps, agent: string, e: SendLedgerEntry): string | null {
  const id = (e.result as any)?.message_id;
  if ((e.state !== 'queued' && e.state !== 'held') || typeof id !== 'string' || !/^msg_[A-Za-z0-9_]{1,76}$/.test(id)
      || !ld.messageDelivery) return null;
  try {
    const row = ld.messageDelivery(agent, id);
    // An allowlist: a stuck inject is requeued with its delivered_at left set, and the row may then go processing,
    // failed, dead_letter or expired (Claude gate on bd530128); only a row still delivered (or read) was received.
    return row && row.delivered_at && DELIVERED_MAIL.has(row.status) ? row.delivered_at : null;
  } catch { return null; }
}

/** The client's name for this send (body client_send_id, else the X-Client-Send-Id header): undefined when there is
 *  none, null when it is malformed. */
export function clientSendIdOf(req: Request): string | null | undefined {
  const raw = (req.body as any)?.client_send_id ?? req.headers?.['x-client-send-id'];
  if (raw === undefined || raw === null || raw === '') return undefined;
  const id = String(Array.isArray(raw) ? raw[0] : raw).trim();
  return CLIENT_SEND_ID_RE.test(id) ? id : null;
}

/** A repeat of a send the ledger already holds: its answer, and nothing typed again. Still being typed: 202 for a
 *  client that reads it, else today's `unknown` (the client checks the transcript, never says "not sent"). */
function answerFromLedger(res: Response, e: SendLedgerEntry, acceptsAccepted = true): void {
  const base = { client_send_id: e.client_send_id, replayed: true };
  if (e.state === 'accepted') {
    if (acceptsAccepted) res.status(202).json({ state: 'accepted', ...base });
    else res.status(502).json({ state: 'unknown', reason: 'in_flight', ...base });
    return;
  }
  // The API restarted while this send was being typed: it may have landed. Same contract as a gateway `unknown`
  // (the client checks the transcript; it never says "not sent").
  if (e.state === 'unconfirmed' || !e.result || e.http_status === null) {
    res.status(502).json({ state: 'unknown', reason: 'unconfirmed', ...base });
    return;
  }
  res.status(e.http_status).json({ ...e.result, ...base });
}

/** POST /api/agents/:id/send. Without a client_send_id: exactly handleAgentSend. With one: the send is written to the
 *  ledger BEFORE anything is typed; a repeat of the same id answers from the ledger and types nothing; a new one runs
 *  handleAgentSend and answers its real outcome if it is done within acceptWaitMs, else 202 {state:'accepted'} at once
 *  while the inject finishes. Either way the outcome lands on the ledger row and goes out as a status-stream `send`
 *  event. A ledger that cannot be opened or written falls back to today's path (the send matters more than the name). */
export async function handleNamedSend(deps: AgentSendDeps, ld: SendLedgerDeps, req: Request, res: Response): Promise<void> {
  const id = clientSendIdOf(req);
  // Named sends speak the state enum (202 accepted, the ledger's states): a client without 'send-states' reads the
  // legacy {ok} shapes, so its id is ignored and it gets exactly today's answers.
  if (id === undefined || !clientWantsSendStates(req)) return handleAgentSend(deps, req, res);
  if (id === null) { res.status(400).json({ error: 'bad client_send_id' }); return; }
  const agent = String(req.params.id || '').trim();
  const acceptsAccepted = clientAcceptsAccepted(req);
  let ledger: Pick<SendLedger, 'claim' | 'finish' | 'get'>;
  let seen: SendLedgerEntry | null;
  try {
    ledger = ld.ledger();
    seen = ledger.claim(agent, id);
  } catch (err) {
    // A row this id already has (a busy or failing ledger on the retry) must still never be typed again.
    let prior: SendLedgerEntry | null = null;
    try { prior = ld.ledger().get(agent, id); } catch { /* unreadable too: nothing known about this id */ }
    if (prior) { answerFromLedger(res, prior, acceptsAccepted); return; }
    console.error('[agent-send] send ledger unavailable, sending unnamed:', (err as any)?.message || err);
    return handleAgentSend(deps, req, res);
  }
  if (seen) { answerFromLedger(res, seen, acceptsAccepted); return; }

  let status = 500;
  let body: Record<string, unknown> = { ok: false, error: 'internal error' };
  const capture = {
    status(code: number) { status = code; return capture; },
    json(b: Record<string, unknown>) { body = b; return capture; },
  } as unknown as Response;
  const key = sendKey(agent, id);
  // A new attempt (or one re-claimed after a send that typed nothing, e.g. "Overwrite draft & send"): an earlier
  // attempt's press has landed and answered, and must not answer for this one (Claude gate on 9685ed66).
  sendNowIntents.delete(key);
  sendsInFlight.add(key);
  const run = handleAgentSend(deps, req, capture)
    .catch((err) => {
      console.error('[agent-send] unhandled error:', err);
      status = 500;
      body = { ok: false, error: 'internal error' };
    })
    .then(() => {
      let state: string;
      try { state = ledger.finish(agent, id, status, body); }
      catch (err) { console.error('[agent-send] send ledger finish failed:', (err as any)?.message || err); state = stateOf(status, body); }
      try { ld.publish?.({ seat: agent, client_send_id: id, state, ts: new Date().toISOString() }); }
      catch { /* a stream hiccup never fails the send: the row has it */ }
      // A send-now pressed while this was being typed fires now, with no wait for the client to learn the id.
      sendsInFlight.delete(key);
      sendNowIntents.get(key)?.fire?.(status, body);
    });
  if (!acceptsAccepted) {                 // written first and never typed twice, but answered only when done
    await run;
    res.status(status).json({ ...body, client_send_id: id });
    return;
  }
  let timer: NodeJS.Timeout | undefined;
  const finished = await Promise.race([
    run.then(() => true),
    new Promise<boolean>((resolve) => { timer = setTimeout(() => resolve(false), ld.acceptWaitMs ?? ACCEPT_WAIT_MS); }),
  ]);
  if (timer) clearTimeout(timer);
  if (finished) { res.status(status).json({ ...body, client_send_id: id }); return; }
  res.status(202).json({ state: 'accepted', client_send_id: id });
}

/** GET /api/agents/:id/send/:client_send_id: a named send's state, and the route's full answer once it is final. A
 *  queued (delivered-steer) send that has gone into the agent since reads as delivered with delivered_at, and its
 *  outcome and message_id go, so the Queued chip goes (asked of the gateway once when this process did not see it). */
export async function handleSendStatus(ld: SendLedgerDeps, req: Request, res: Response): Promise<void> {
  const agent = String(req.params.id || '').trim();
  const id = String(req.params.sendId || '').trim();
  if (!CLIENT_SEND_ID_RE.test(id)) { res.status(400).json({ error: 'bad client_send_id' }); return; }
  const e = ld.ledger().get(agent, id);
  if (!e) { res.status(404).json({ error: 'unknown send', client_send_id: id }); return; }
  let deliveredAt = deliveredSince(ld, agent, e);
  const steerId = (e.result as any)?.outcome === 'delivered-steer' ? (e.result as any)?.message_id : undefined;
  if (!deliveredAt && typeof steerId === 'string' && STEER_ID.test(steerId)) {
    let at = steerDelivered.get(steerId) ?? null;
    if (at === null && ld.steerSentAt) {
      at = await ld.steerSentAt(agent, steerId).catch(() => null);
      if (at !== null) rememberSteerDelivered(steerId, at);
    }
    if (at !== null) deliveredAt = new Date(at * 1000).toISOString();
  }
  // The result says it too: a client that spreads result over state (dashboard sendAccepted.ts rowAnswer) reads it
  // there, and keys its chip on outcome before state (pendingSends.ts kindFor: "held" is the Queued chip), so the
  // parked "held" goes. Which pane state the mail met is not on the row, so no new outcome is claimed for it. Its
  // msg_ id goes too: a delivered bubble's chip offers Send now for any message_id, and /send-now takes only a steer
  // id (Claude gate on e468d80a); the ledger row keeps it.
  let result = e.result;
  if (deliveredAt) {
    const { outcome: _parked, message_id: _mail, ...rest } = (e.result ?? {}) as Record<string, unknown>;
    result = { ...rest, state: 'delivered', delivered_at: deliveredAt };
  }
  const sendNow = sendNowOf(agent, id);
  res.status(200).json({ client_send_id: e.client_send_id, state: deliveredAt ? 'delivered' : e.state,
                         ...(deliveredAt ? { delivered_at: deliveredAt } : {}), http_status: e.http_status, result,
                         ...(sendNow ? { send_now: sendNow } : {}),
                         created_at: e.created_at, updated_at: e.updated_at });
}

// ── send-now by client_send_id: a press while the send is still being typed acts the moment it lands ──────────────
// Shaw 2026-12-11 (gm msg_302fca9a): "instant sending the moment that button is clicked". A send answered 202 accepted
// has no message id yet, so the chip had to wait for one before it could POST /send-now (3.0 s measured). Now the
// press names the send by client_send_id: still being typed, it is armed and fires as soon as handleNamedSend's inject
// returns; already typed, it acts at once. A queued steer goes to the CLI's send-now, mail held for the seat goes to
// deliver-now, a send already submitted needs nothing. One action per send (a double press = one send).

/** Named sends whose inject is still running in this process (handleNamedSend): only these can be armed. */
const sendsInFlight = new Set<string>();
interface SendNowAnswer { status: number; body: Record<string, unknown> }
interface SendNowIntent {
  state: 'armed' | 'running' | 'done';
  at: number;
  answer?: SendNowAnswer;
  /** Set while armed: handleNamedSend calls it with the send's answer once the inject returns. */
  fire?: (status: number, body: Record<string, unknown>) => void;
}
const sendNowIntents = new Map<string, SendNowIntent>();
const INTENT_TTL_MS = 60 * 60 * 1000;
const INTENTS_MAX = 2000;
const sendKey = (agent: string, id: string) => `${agent}\u0000${id}`;

function pruneIntents(now: number): void {
  for (const [k, v] of sendNowIntents) {
    if (sendNowIntents.size <= INTENTS_MAX && now - v.at < INTENT_TTL_MS) break;   // insertion order: oldest first
    if (v.state !== 'armed' && v.state !== 'running') sendNowIntents.delete(k);
  }
}

/** The send-now press's answer for a send that has landed, from what the send became. */
async function actOnLandedSend(deps: AgentSendNowDeps, req: Request, agentId: string, session: string,
  status: number, body: Record<string, unknown>): Promise<SendNowAnswer> {
  const mid = typeof body.message_id === 'string' ? body.message_id : '';
  if (STEER_ID.test(mid)) {
    // The CLI holds it in its queue: the same send-now as a press that names the id (its answers unchanged).
    let st = 500;
    let out: Record<string, unknown> = { ok: false, error: 'internal error' };
    const capture = {
      status(code: number) { st = code; return capture; },
      json(b: Record<string, unknown>) { out = b; return capture; },
    } as unknown as Response;
    const asIfNamed = Object.assign(Object.create(req), { params: { ...req.params, id: agentId }, body: { message_id: mid } });
    await handleAgentSendNow(deps, asIfNamed as Request, capture);
    return { status: st, body: out };
  }
  if (DELIVER_NOW_ID.test(mid)) {
    // Mail held for the seat: release that one message, as a chip's Deliver now does.
    if (!deps.deliverNow) return { status: 501, body: { outcome: 'unsupported', session, error: 'Deliver now is not available here.' } };
    try {
      const r = await deps.deliverNow(session, mid, principal(req)?.username);
      return { status: r.status, body: { ...(r.body && typeof r.body === 'object' ? r.body : {}), via: 'deliver-now', message_id: mid } };
    } catch {
      return { status: 502, body: { state: 'unknown', outcome: 'unknown', session, message_id: mid, error: SEND_NOW_WORDS.unknown } };
    }
  }
  // Typed and submitted at once (a pane that was free): nothing is waiting, so nothing more is sent.
  if (status === 200 && body.state === 'delivered' && body.outcome !== 'delivered-steer') {
    return { status: 200, body: { outcome: 'already-sent', session } };
  }
  return { status: 200, body: { outcome: 'not-queued', session, send_state: stateOf(status, body) } };
}

/** POST /api/agents/:id/send-now {client_send_id} (also /deliver-now with one): send-now for a named send, by its
 *  client name. 202 {outcome:"armed"} while the send is still being typed (it fires the moment the inject returns; the
 *  result goes on GET /send/:client_send_id as `send_now` {state, http_status, outcome, and when the answer carried
 *  them reason, error, step_ended, also_submitted, also_submitted_kinds} and out as a status-stream `send` event); else the answer
 *  of what it did: POST /send-now's answers for a queued steer, deliver-now's (via:"deliver-now") for held mail,
 *  {outcome:"already-sent"} for a send already submitted, {outcome:"not-queued"} otherwise. A repeat press replays
 *  the first press's answer (replayed:true) and sends nothing. 404 {outcome:"unknown-id"} for a send not on the
 *  ledger; 409 {outcome:"refused", reason:"unconfirmed"} for one an API restart left unconfirmed. */
export async function handleSendNowByClientId(deps: AgentSendNowDeps, ld: SendLedgerDeps, req: Request, res: Response): Promise<void> {
  const agentId = String(req.params.id || '').trim();
  const id = String((req.body || {}).client_send_id ?? '').trim();
  if (!agentId || !CLIENT_SEND_ID_RE.test(id)) { res.status(400).json({ error: 'A client_send_id from a named send is required.' }); return; }
  if (!deps.agentExists(agentId)) { res.status(404).json({ ok: false, error: 'unknown agent', agent: agentId }); return; }
  if (!actingAgent(req)) { res.status(401).json({ ok: false, error: 'unauthenticated' }); return; }
  const session = deps.resolveSession(agentId);
  const key = sendKey(agentId, id);
  const now = Date.now();
  pruneIntents(now);
  const prior = sendNowIntents.get(key);
  if (prior) {
    if (prior.state === 'done' && prior.answer) res.status(prior.answer.status).json({ ...prior.answer.body, client_send_id: id, replayed: true });
    else res.status(202).json({ outcome: 'armed', session, client_send_id: id, replayed: true });
    return;
  }
  let e: SendLedgerEntry | null;
  try { e = ld.ledger().get(agentId, id); }
  catch { res.status(503).json({ outcome: 'refused', reason: 'ledger-unavailable', session, error: SEND_NOW_WORDS.failed }); return; }
  if (!e) {
    res.status(404).json({ outcome: 'unknown-id', session, client_send_id: id, error: 'That send is not known here; nothing was sent.' });
    return;
  }
  const unconfirmed = () => res.status(409).json({ outcome: 'refused', reason: 'unconfirmed', session, client_send_id: id,
    error: 'That send could not be confirmed, so nothing more was sent.' });
  if (e.state === 'unconfirmed' || (e.state === 'accepted' && !sendsInFlight.has(key))) { unconfirmed(); return; }

  const intent: SendNowIntent = { state: 'armed', at: now };
  sendNowIntents.set(key, intent);
  const run = async (status: number, body: Record<string, unknown>): Promise<SendNowAnswer> => {
    intent.state = 'running';
    let answer: SendNowAnswer;
    try { answer = await actOnLandedSend(deps, req, agentId, session, status, body); }
    catch (err) {
      console.error('[agent-send] send-now by client_send_id failed:', (err as any)?.message || err);
      answer = { status: 502, body: { state: 'unknown', outcome: 'unknown', session, error: SEND_NOW_WORDS.unknown } };
    }
    intent.state = 'done';
    intent.answer = answer;
    // Both paths say what it did on the stream: a repeat press answered 202 waits for this, as an armed one does.
    try { ld.publish?.({ seat: agentId, client_send_id: id, state: stateOf(status, body),
                         send_now: String(answer.body.outcome ?? 'unknown'), ts: new Date().toISOString() }); }
    catch { /* the row has it */ }
    return answer;
  };

  if (e.state === 'accepted') {
    intent.fire = (status, body) => {
      intent.fire = undefined;
      const landed = Date.now();
      void run(status, body).then((a) => {
        console.log(`[agent-send] send-now armed ${agentId}/${id}: ${String(a.body.outcome ?? a.status)} `
          + `(fired at the send's landing, ${landed - now} ms after the press)`);
      });
    };
    console.log(`[agent-send] send-now armed ${agentId}/${id} while it is being typed`);
    res.status(202).json({ outcome: 'armed', session, client_send_id: id });
    return;
  }
  const a = await run(e.http_status ?? 0, (e.result ?? {}) as Record<string, unknown>);
  res.status(a.status).json({ ...a.body, client_send_id: id });
}

/** A named send's send-now, for GET /send/:client_send_id: armed, running, or what it did. */
function sendNowOf(agent: string, id: string): Record<string, unknown> | undefined {
  const it = sendNowIntents.get(sendKey(agent, id));
  if (!it) return undefined;
  if (it.state !== 'done' || !it.answer) return { state: it.state };
  // Why it went the way it did, from the press's own answer (gm msg_f16f8df9: a refused press shows its real reason;
  // a delivered one its step facts). Only the fields the send-now answers already carry, and only well-formed.
  const b = it.answer.body;
  const str = (v: unknown, max: number) => (typeof v === 'string' && v.trim() ? v.trim().slice(0, max) : undefined);
  const ids = (v: unknown) => (Array.isArray(v) ? v.filter((k): k is string => typeof k === 'string' && STEER_ID.test(k)) : undefined);
  const kinds = (v: unknown) => (Array.isArray(v) ? v.filter((k): k is string => typeof k === 'string').map((k) => k.slice(0, 40)) : undefined);
  const detail: Record<string, unknown> = {
    reason: str(b.reason, 80), error: str(b.error, 400),
    step_ended: (STEP_ENDED as readonly string[]).includes(String(b.step_ended)) ? b.step_ended : undefined,
    also_submitted: ids(b.also_submitted), also_submitted_kinds: kinds(b.also_submitted_kinds),
  };
  for (const k of Object.keys(detail)) if (detail[k] === undefined) delete detail[k];
  return { state: 'done', http_status: it.answer.status, outcome: str(b.outcome, 40) ?? null, ...detail };
}

/** Test seam: forget every send in flight and every press. */
export function resetSendNowIntents(): void { sendsInFlight.clear(); sendNowIntents.clear(); }

const router = Router();
// Every /:id route on this router is scoped to the caller's principal — the same rule GET /
// applies (lib/agent-scope.ts). Registered as a param handler so a /:id route added later is
// scoped without anyone remembering to; an out-of-scope id gets the same 404 as an unknown one.
router.param('id', agentScopeParam);

router.post('/:id/send', (req: Request, res: Response) => {
  handleNamedSend(defaultAgentSendDeps, defaultSendLedgerDeps, req, res).catch((err) => {
    // Same rule as the 502 above: an unexpected throw's message routinely
    // carries local paths (ENOENT /Users/...). Log it, don't ship it.
    console.error('[agent-send] unhandled error:', err);
    res.status(500).json({ ok: false, error: 'internal error' });
  });
});

router.get('/:id/send/:sendId', (req: Request, res: Response) => {
  handleSendStatus(defaultSendLedgerDeps, req, res).catch((err) => {
    console.error('[agent-send] send status failed:', err);
    if (!res.headersSent) res.status(500).json({ error: 'internal error' });
  });
});

router.post('/:id/send-now', (req: Request, res: Response) => {
  // A press that names its send by client name (no message id yet): handleSendNowByClientId.
  const b = req.body || {};
  const byName = (b.message_id === undefined || b.message_id === null || b.message_id === '') && b.client_send_id !== undefined;
  (byName ? handleSendNowByClientId(defaultAgentSendNowDeps, defaultSendLedgerDeps, req, res)
    : handleAgentSendNow(defaultAgentSendNowDeps, req, res)).catch((err) => {
    console.error('[agent-send] send-now unhandled error:', err);
    res.status(500).json({ ok: false, error: 'internal error' });
  });
});

export default router;
