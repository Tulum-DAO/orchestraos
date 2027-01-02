/**
 * unified-approvals.ts — Unified approvals API that merges learning proposals
 * and agent approvals into a single queryable endpoint.
 *
 * SPEC all-model-parity R5 (web convergence): the agent-approval lane now reads
 * and writes the CANONICAL `approval_requests` store (state/tasks.db) via the
 * one approval service (scripts/approval.py), the SAME ledger iOS + watch use.
 * The pre-convergence behaviour (read state/approvals/pending, write a
 * filesystem move + a deprecated queue/inbox/ JSON) is retired:
 *   - GET dual-READS during transition (§2.3): the canonical pending feed
 *     UNION the frozen filesystem pending/ (canonical wins on op_key/id
 *     collision). Writes go canonical-only — no dual-write.
 *   - approve/deny route the answer through canonicalAnswer() -> the canonical
 *     record_answer -> fire_resume path, so a web answer resolves on watch/iOS
 *     too (split-brain closed). No more queue/inbox side-channel.
 * Learning proposals (prop_*) keep their learning.db lifecycle unchanged.
 */

import { Router, type Request, type Response } from 'express';
import { execFileSync } from 'child_process';
import { createHash } from 'crypto';
import { join } from 'path';
import { existsSync, readFileSync, readdirSync } from 'fs';
import { loadConfig } from '../lib/config.js';
import {
  readCanonicalPending,
  readCanonicalPendingCached,
  readCanonicalPendingOrNull,
  canonicalAnswer,
  answerPeer,
  canonicalVoiceReopen,
  answerRefusalStatus,
  readCanonicalHistory,
  type CanonicalRow,
  type CanonicalHistoryRow,
  type HistoryQuery,
  type AnswerResult,
} from './_canonical-approvals.js';
import { servedLink, evidenceWithoutLink, cleanSecretMenu, type CardLink } from '../lib/cardLink.js';
import { servedJobId, servedPrepDone } from '../lib/cardJob.js';
import { clientConnects, connectRow } from '../lib/connectCard.js';
import { decideByText, decideByAt } from '../lib/decide-by.js';
import { principal, installRole, type InstallRole, type Principal } from '../lib/principal.js';
import { dismissCard, defaultDismissDeps, type DismissFields } from '../lib/approval-dismiss.js';
import {
  isUnscopedAdmin,
  canPrincipalSeeCard,
  makeApprovalScopeParam,
  defaultApprovalScopeDeps,
} from '../lib/approval-scope.js';

const router = Router();

/** A card id as agents write it in chat: apr_ + the 8-hex head of the full id (apr_539091a7 for
 *  apr_539091a7_93834637). A card chip opens the card by it (Shaw order 2026-12-03, gm msg_d2959ffb). */
export const SHORT_CARD_ID = /^apr_[0-9a-f]{8}$/;
/** At most this many ids in a short id's 409; `more: true` says the list is cut. */
const SHORT_ID_MAX_IDS = 5;

/** The asking agent of a pending canonical card, for the /:id scope check (lib/approval-scope). A short id counts only
 *  when exactly one pending card has that head, so a scoped caller sees by short id exactly what it sees by full id. */
export function pendingAgentOf(rows: { id: string; from_agent?: string | null }[], id: string): string | null {
  if (SHORT_CARD_ID.test(id)) {
    const hits = rows.filter((r) => r.id.startsWith(`${id}_`));
    return hits.length === 1 ? hits[0].from_agent ?? null : null;
  }
  return rows.find((r) => r.id === id)?.from_agent ?? null;
}
const pendingCardAgent = (id: string): string | null => pendingAgentOf(readCanonicalPending(), id);

// Every /:id route (approve, deny, answer, and any added later) is scoped before its handler
// runs: no identity is a 401, and a card outside the caller's scope is the route's own 404.
export const approvalScopeParam = makeApprovalScopeParam(defaultApprovalScopeDeps(pendingCardAgent));
router.param('id', approvalScopeParam);
const ORCHESTRA = process.env.ORCHESTRA_DIR || loadConfig().dataDir;
const DB_PATH = join(ORCHESTRA, 'state', 'learning.db');
// Frozen filesystem store — dual-READ only (retires when pending/ drains, §2.1).
const AGENT_PENDING = join(ORCHESTRA, 'state', 'approvals', 'pending');
const AGENT_RESOLVED = join(ORCHESTRA, 'state', 'approvals', 'resolved');

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function queryDb(sql: string, params: string[] = []): any[] {
  if (!existsSync(DB_PATH)) return [];
  try {
    const script = `
import sqlite3, json, sys
conn = sqlite3.connect("${DB_PATH}", timeout=2)
conn.row_factory = sqlite3.Row
rows = conn.execute("""${sql.replace(/"/g, '\\"')}""", ${JSON.stringify(params)}).fetchall()
conn.close()
print(json.dumps([dict(r) for r in rows], default=str))
`;
    const result = execFileSync('python3', ['-c', script], {
      timeout: 5000,
      encoding: 'utf-8',
    });
    return JSON.parse(result.trim());
  } catch {
    return [];
  }
}

// Request values reach python ONLY as argv (sys.argv[1..]), never inside the script text: the proposal
// id and the free-text reason used to be pasted into the source, the same class as learning.ts's
// approve/reject (fixed there first).
function execDb(script: string, args: string[] = []): any {
  try {
    const result = execFileSync('python3', ['-c', script, ...args], {
      timeout: 5000,
      encoding: 'utf-8',
    });
    return JSON.parse(result.trim());
  } catch (err: any) {
    return { error: err.message };
  }
}

function readJSON(path: string): any | null {
  try {
    return JSON.parse(readFileSync(path, 'utf-8'));
  } catch {
    return null;
  }
}

function readDir(dir: string): string[] {
  if (!existsSync(dir)) return [];
  return readdirSync(dir).filter((f) => f.endsWith('.json'));
}

// ---------------------------------------------------------------------------
// W5 capability gate (DOCS/SURFACE_CONTRACTS.md §1.1b) — TS-side equivalent
// of scripts/watch_gateway.py's _client_hydrates_multipart /
// _failsafe_unhydrated_multipart / gate_menu_rows_for_client. EVERY endpoint
// that returns an approval/menu ROW to a client MUST apply this gate: a
// multipart && !walk_complete row served raw to a non-capable client is an
// answerable broken card. This route joins /pending-approvals + /approvals/
// {id} (watch_gateway) on the W5 known-gated-egress list (DOCS/
// SURFACE_CONTRACTS.md).
// ---------------------------------------------------------------------------

export function clientHydratesMultipart(req: Request): boolean {
  const cap = (req.headers['x-client-capabilities'] as string) || '';
  const toks = new Set(
    cap.split(/[,\s]+/).map((t) => t.trim().toLowerCase()).filter(Boolean)
  );
  return toks.has('hydrates-multipart');
}

export function failsafeUnhydratedMultipart(row: CanonicalRow, capable: boolean): CanonicalRow {
  const menu = row.menu;
  if (!menu || typeof menu !== 'object') return row;
  if (!(menu.multipart && !menu.walk_complete)) return row; // single-part / hydrated
  if (capable) return row; // capable client hydrates it itself
  return {
    ...row,
    menu: {
      ...menu,
      read_only: true,
      fail_safe: true,
      options: [],
      notice: 'Multi-part menu — open the agent to answer.',
    },
    options: [],
  };
}

export function gateMenuRowsForClient(rows: CanonicalRow[], req: Request): CanonicalRow[] {
  const capable = clientHydratesMultipart(req);
  const connects = clientConnects(req);
  // A Connect card: the masked spec only to a client that sends the `connect` capability, a read-only notice to any
  // other; never the expected account or the client NAME, never anything to tap (lib/connectCard.ts).
  return rows.map((r) => connectRow(claudeAuthRow(failsafeUnhydratedMultipart(r, capable)), connects));
}

/** A sign-in card (kind 'claude_auth', scripts/auth_watch.py): nothing to tap on the web feed, it closes itself once
 *  the sign-in is verified. The web's sign-in panel reads /api/auth/status, not this row; the spec keys are rebuilt
 *  from a fixed list, as the gateway does (_claude_auth_row). */
export function claudeAuthRow(r: CanonicalRow): CanonicalRow {
  if (!r || r.kind !== 'claude_auth') return r;
  const spec = r.menu && typeof r.menu === 'object' ? (r.menu as any).claude_auth : null;
  const keep = spec && typeof spec === 'object'
    ? { phase: spec.phase ?? null, state: spec.state ?? null, refresh_expires_at: spec.refresh_expires_at ?? null,
        episode: spec.episode ?? null }
    : null;
  return { ...r, options: [], menu: { options: [], ...(keep ? { claude_auth: keep } : { read_only: true }) } };
}

// ---------------------------------------------------------------------------
// Normalizers — transform source-specific shapes into the unified schema
// ---------------------------------------------------------------------------

export interface UnifiedApproval {
  id: string;
  type: 'learning' | 'agent' | 'deployment';
  urgency: 'low' | 'normal' | 'critical';
  status: 'pending' | 'approved' | 'rejected';
  title: string;
  description: string;
  risk_level: 'low' | 'medium' | 'high';
  evidence_summary: string;
  qa_verdict: string | null;
  sandbox_result: { passed: boolean; total: number; failed: string[] } | null;
  onepager_url: string | null;
  created_at: string;
  updated_at: string;
  source: 'learning_engine' | 'agent_request' | 'deployment_gate';
  // gm-mine-menu-card seam 1: additive pass-through of the canonical row's
  // kind/menu/options so a kind='menu' row can render its options on the web
  // dashboard (Approvals.tsx / Inbox.tsx). None/undefined on every other row
  // — no existing field above changes shape or meaning.
  kind?: string | null;
  menu?: CanonicalRow['menu'];
  options?: string[] | null;
  // The seat that asked, so a card can say who it is from. Additive; null when
  // the source row does not name one (learning proposals).
  agent_id?: string | null;
  /** The row's dedup key (canonical rows): a terminal menu bridged into a card has `menu:<session>:…`. */
  op_key?: string | null;
  /** A snoozed task for you (kind 'human_task'): when it comes back (ISO); null otherwise. */
  snoozed_until?: string | null;
  /** A waiting card whose last tap was not sent: why, in plain words, and "tap your answer again". Null otherwise. */
  not_sent?: string | null;
  /** The canonical row's parsed evidence object, when it has one (additive). An outward-action card
   *  carries `evidence.action` = {hash, action, state, reason, updated_at}: the same truth the phone
   *  and watch read from the gateway poll. Absent when the row has no (or invalid) evidence. */
  evidence?: Record<string, unknown>;
  /** The card's one button {url, label} (scripts/card_link.py), or null. A secure form's is menu.secret.link. */
  link?: CardLink | null;
  /** The person-job this card belongs to and what is already done for it (contract now-tray v1.6), each null when
   *  it has none (lib/cardJob: the rules of scripts/card_job.py). */
  job_id?: string | null;
  prep_done?: string | null;
  /** The "Decide by:" opener of the card's description (lib/decide-by): the text up to the first " · ", and the
   *  instant it names when that is unambiguous (ISO with the zone's offset). Null when there is none. */
  decide_by?: string | null;
  decide_by_at?: string | null;
}

/** decide_by / decide_by_at of a description written at `createdAt`. */
function decideBy(description: string, createdAt: string): { decide_by: string | null; decide_by_at: string | null } {
  const text = decideByText(description);
  const cfg = loadConfig();
  return { decide_by: text,
    decide_by_at: text ? decideByAt(text, createdAt, { zone: cfg.operatorTimezone, labels: cfg.zoneLabels }) : null };
}

function normalizeProposal(p: any): UnifiedApproval {
  // Map learning engine statuses to unified statuses
  let status: UnifiedApproval['status'] = 'pending';
  if (['approved', 'applied'].includes(p.status)) status = 'approved';
  else if (p.status === 'rejected') status = 'rejected';

  // Map risk_level to our enum
  let riskLevel: UnifiedApproval['risk_level'] = 'medium';
  if (p.risk_level === 'low') riskLevel = 'low';
  else if (p.risk_level === 'high') riskLevel = 'high';

  // Determine urgency from risk
  let urgency: UnifiedApproval['urgency'] = 'normal';
  if (riskLevel === 'high') urgency = 'critical';
  else if (riskLevel === 'low') urgency = 'low';

  // Parse sandbox_result if stored as JSON string
  let sandboxResult: UnifiedApproval['sandbox_result'] = null;
  if (p.sandbox_result) {
    try {
      sandboxResult =
        typeof p.sandbox_result === 'string'
          ? JSON.parse(p.sandbox_result)
          : p.sandbox_result;
    } catch {
      /* ignore parse errors */
    }
  }

  // Human-readable mechanism labels
  const mechanismLabels: Record<string, string> = {
    prompt_injection: 'Updates Jarvis behavior',
    code_guardrail: 'Adds code-level guardrail',
    tool_routing: 'Changes tool routing',
    rate_limit: 'Adjusts rate limiting',
    fallback_chain: 'Updates fallback behavior',
    parameter_default: 'Changes default setting',
  };

  // Parse evidence for inline display
  let evidenceText = '';
  let patternType = '';
  try {
    const ev = typeof p.evidence === 'string' ? JSON.parse(p.evidence) : (p.evidence || {});
    const corrections = ev.corrections || [];
    if (corrections.length > 0) {
      evidenceText = `Based on ${ev.sample_size || corrections.length} correction(s): "${corrections[0]}"`;
      patternType = 'correction';
    } else if (ev.failure_rate) {
      evidenceText = `Fails ${Math.round(ev.failure_rate * 100)}% of the time across ${ev.sample_size || '?'} interactions`;
      patternType = 'failure';
    } else if (ev.sample_size) {
      evidenceText = `Detected from ${ev.sample_size} interactions (confidence: ${ev.confidence || '?'})`;
    }
  } catch { /* ignore */ }

  return {
    id: p.proposal_id,
    type: 'learning' as const,
    urgency,
    status,
    title: p.tldr || p.description?.slice(0, 80) || 'Learning Proposal',
    description: p.description || '',
    risk_level: riskLevel,
    evidence_summary: evidenceText || mechanismLabels[p.mechanism] || p.mechanism || '',
    qa_verdict: p.qa_verdict || null,
    sandbox_result: sandboxResult,
    onepager_url: `/api/learning/proposals/${p.proposal_id}/onepager`,
    created_at: p.created_at || '',
    updated_at: p.updated_at || p.created_at || '',
    source: 'learning_engine',
    // Extra fields for rich card
    mechanism_label: mechanismLabels[p.mechanism] || p.mechanism || '',
    rule_text: p.change_content || '',
    pattern_type: patternType || p.type || '',
    initiated_by: patternType === 'correction' ? 'operator' : 'system',
    ...decideBy(p.description || '', p.created_at || ''),
  } as any;
}

/**
 * A canonical `approval_requests` row -> the unified card. The canonical
 * pending feed only carries status='pending' rows, so these always render as
 * pending; an answer transitions the ledger row and it drops from the next
 * poll (resolve-everywhere). Identity fields (provider/seat_id/...) are
 * provenance only and never change the card shape.
 */
/** A card's link exactly as {url, label}, checked again (lib/cardLink: the rules of scripts/card_link.py), or null:
 *  nothing else rides out on it. */
export function cardLink(v: unknown): CardLink | null {
  return servedLink(v);
}

export function normalizeCanonical(r: CanonicalRow): UnifiedApproval {
  let riskLevel: UnifiedApproval['risk_level'] = 'medium';
  if (r.risk_level === 'low') riskLevel = 'low';
  else if (r.risk_level === 'high') riskLevel = 'high';

  let urgency: UnifiedApproval['urgency'] = 'normal';
  if (riskLevel === 'high') urgency = 'critical';
  else if (riskLevel === 'low') urgency = 'low';

  // Additive passthrough of the row's evidence (outward-action ledger V7a): a JSON object is handed
  // through parsed; anything absent or unparseable omits the key, so every other row is unchanged.
  let evidence: Record<string, unknown> | undefined;
  if (typeof r.evidence === 'string' && r.evidence) {
    try {
      const parsed = JSON.parse(r.evidence);
      // evidence.link rides out only as the checked top-level `link`, never raw in here.
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) evidence = evidenceWithoutLink(parsed);
    } catch {
      /* not JSON: omitted */
    }
  }

  return {
    id: r.id,
    type: 'agent',
    urgency,
    status: 'pending',
    title: r.question || `Agent request from ${r.from_agent || 'unknown'}`,
    description: r.summary || r.question || '',
    risk_level: riskLevel,
    evidence_summary: '',
    qa_verdict: null,
    sandbox_result: null,
    onepager_url: null,
    created_at: r.created_at || '',
    updated_at: r.created_at || '',
    source: 'agent_request',
    // Additive pass-through (gm-mine-menu-card seam 1) — see UnifiedApproval.
    kind: r.kind ?? null,
    menu: (cleanSecretMenu(r.menu ?? null) as CanonicalRow['menu']) ?? null,
    options: r.options ?? null,
    agent_id: r.from_agent || null,
    // A terminal menu bridged into a card has a `menu:<session>:…` key: the dashboard keeps it to a pick OR words.
    op_key: r.op_key ?? null,
    // A snoozed task for you: when it comes back, so the dashboard can say so and draw it last (as the phone does).
    snoozed_until: r.snoozed_until ?? null,
    // The last tap was not sent (a pick + note refused before anything was typed): the card says so, a re-tap answers.
    not_sent: r.not_sent ?? null,
    // The card's one button (checked by approval.py's feed; a malformed row already came through as null).
    link: cardLink(r.link),
    // The person-job fields, checked again (lib/cardJob), null when absent (contract now-tray v1.6).
    job_id: servedJobId(r.job_id),
    prep_done: servedPrepDone(r.prep_done),
    ...(evidence !== undefined ? { evidence } : {}),
    ...decideBy(r.summary || r.question || '', r.created_at || ''),
  };
}

function normalizeAgentApproval(a: any, filename: string): UnifiedApproval {
  const id = a.id || filename.replace('.json', '');

  // Map agent approval statuses
  let status: UnifiedApproval['status'] = 'pending';
  if (a.status === 'approved') status = 'approved';
  else if (['denied', 'rejected'].includes(a.status)) status = 'rejected';

  // Determine urgency from priority or category
  let urgency: UnifiedApproval['urgency'] = 'normal';
  if (a.urgency === 'critical' || a.priority === 'critical') urgency = 'critical';
  else if (a.urgency === 'low' || a.priority === 'low') urgency = 'low';

  // Risk level from category or explicit field
  let riskLevel: UnifiedApproval['risk_level'] = 'medium';
  if (a.risk_level === 'low' || a.risk === 'low') riskLevel = 'low';
  else if (a.risk_level === 'high' || a.risk === 'high') riskLevel = 'high';

  return {
    id,
    type: a.type === 'deployment' ? 'deployment' : 'agent',
    urgency,
    status,
    title: a.title || a.action?.slice(0, 80) || `Agent request from ${a.agent_id || 'unknown'}`,
    description: a.description || a.action || a.reason || '',
    risk_level: riskLevel,
    evidence_summary: a.context || a.evidence || '',
    qa_verdict: a.qa_verdict || null,
    sandbox_result: null,
    onepager_url: null,
    created_at: a.created || a.created_at || a.timestamp || '',
    updated_at: a.resolved_at || a.updated_at || a.created || '',
    source: a.type === 'deployment' ? 'deployment_gate' : 'agent_request',
    agent_id: a.agent_id || a.from_agent || null,
    ...decideBy(a.description || a.action || a.reason || '', a.created || a.created_at || a.timestamp || ''),
  };
}

// ---------------------------------------------------------------------------
// GET /api/approvals/unified — list all approval items
// ---------------------------------------------------------------------------

router.get('/', async (req: Request, res: Response) => {
  const who = principal(req);
  if (!who) { res.status(401).json({ error: 'unauthenticated' }); return; }
  if (req.query.status === 'answered') { await sendHistory(req, res, who); return; }
  res.json(scopeItems(await listItems(req), who));
});

// ---------------------------------------------------------------------------
// GET /api/approvals/unified?status=answered — the answered-card history
// ---------------------------------------------------------------------------
// The web's copy of the phone's history (watch_gateway GET /history), read through the ONE canonical service
// (`approval.py history --json`, _canonical-approvals.readCanonicalHistory). Newest-ended first, paged by
// (`next_before`, `next_before_id`): pass them back as ?before= & ?before_id=, a keyset cursor on (ended, id), so
// rows that end on the same stamp are never skipped at a page boundary. ?before alone is a plain "ended before".
// Other query values: ?limit (1..200, default 50), ?since, ?agent.

/** One ended card on the web. `status` is the ledger's own word (answered, resumed, discarded, retired, submitted,
 *  ...); `outcome` is the one a UI draws. */
export interface HistoryApproval extends Omit<UnifiedApproval, 'status'> {
  status: string;
  /** When it ended: answered_at || discarded_at || retired_at. */
  answered_at: string | null;
  answer: string | null;
  /** The answer in words: Approve / Deny, or the picked option's label; null otherwise. */
  answer_label: string | null;
  answer_text: string | null;
  /** Where it was answered and on which device (its label only, never its paired-device id). */
  answered_by: { surface: string | null; label: string | null };
  outcome: 'approved' | 'denied' | 'answered' | 'retired' | 'expired';
  retired?: CanonicalHistoryRow['retired'];
  questionnaire?: CanonicalHistoryRow['questionnaire'];
  questions?: unknown[];
}

export const HISTORY_LIMIT_MAX = 200;
const HISTORY_LIMIT_DEFAULT = 50;
/** A scoped caller's page is filled from at most this many 200-row reads; past it, next_before carries on. */
const HISTORY_SCAN_PAGES = 5;
const ISO_STAMP = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d{1,9})?)?)?(?:Z|[+-]\d{2}:?\d{2})?$/i;

/** A next_before put into a URL unencoded: its "+00:00" offset arrives as " 00:00". */
const PLUS_AS_SPACE = /^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?) (\d{2}:?\d{2})$/;

/** A query instant: ISO 8601 that is a real date and time (what approval.py's fromisoformat reads), else null. */
export function isoStamp(raw: string): string | null {
  const v = raw.trim().replace(PLUS_AS_SPACE, '$1+$2');
  const m = ISO_STAMP.exec(v);
  if (!m || Number.isNaN(Date.parse(v))) return null;
  const [y, mo, d, h = '0', mi = '0', sec = '0'] = m.slice(1);
  const day = new Date(Date.UTC(+y, +mo - 1, +d));
  if (day.getUTCMonth() !== +mo - 1 || day.getUTCDate() !== +d) return null;
  if (+h > 23 || +mi > 59 || +sec > 59) return null;
  return v;
}

/** A card id as a cursor: printable, no spaces, bounded. */
const CURSOR_ID = /^[\x21-\x7e]{1,200}$/;

/** ?limit / ?before / ?before_id / ?since / ?agent of a history request, or the 400's words. */
export function parseHistoryQuery(query: Request['query']): { q: HistoryQuery } | { error: string } {
  const one = (k: string): string | undefined | null => {
    const v = query[k];
    if (v === undefined) return undefined;
    return typeof v === 'string' ? v : null;           // a repeated or nested value is never a guess
  };
  const limitS = one('limit');
  let limit = HISTORY_LIMIT_DEFAULT;
  if (limitS !== undefined) {
    if (limitS === null || !/^\d+$/.test(limitS) || +limitS < 1 || +limitS > HISTORY_LIMIT_MAX) {
      return { error: `limit must be a whole number from 1 to ${HISTORY_LIMIT_MAX}` };
    }
    limit = +limitS;
  }
  const q: HistoryQuery = { limit };
  for (const k of ['before', 'since'] as const) {
    const v = one(k);
    if (v === undefined) continue;
    const stamp = v === null ? null : isoStamp(v);
    if (!stamp) return { error: `${k} must be an ISO 8601 date-time (e.g. 2026-12-04T15:00:00Z)` };
    q[k] = stamp;
  }
  const beforeId = one('before_id');
  if (beforeId !== undefined) {
    if (beforeId === null || !CURSOR_ID.test(beforeId)) return { error: 'before_id must be one card id' };
    if (!q.before) return { error: 'before_id names a place only together with before (pass next_before and next_before_id)' };
    q.before_id = beforeId;
  }
  const agent = one('agent');
  if (agent === null) return { error: 'agent must be one agent id' };
  if (agent) q.agent = agent;
  return { q };
}

/** The stamp a row is ordered and paged by: the SAME COALESCE approval.py history filters ?before on. */
function endedAt(r: CanonicalHistoryRow): string | null {
  return r.answered_at || r.discarded_at || r.retired_at || r.created_at || null;
}

/**
 * The picked answer in words. option_n is the menu option's `n` (a string digit), matched exactly as the
 * gateway validates it (watch_gateway._validate_option_answer) and the resume digest names it
 * (approval_resume._option_label); menu_parse numbers an option without an `n` from 1, so a row with no menu
 * reads option_n as 1-based into its flat options.
 */
export function answerLabel(r: Pick<CanonicalHistoryRow, 'answer' | 'option_n' | 'menu' | 'options'>): string | null {
  if (r.answer === 'approve') return 'Approve';
  if (r.answer === 'deny') return 'Deny';
  if (r.answer !== 'option' || r.option_n == null) return null;
  const key = String(r.option_n);
  const opt = (r.menu?.options || []).find((o: any) => o && typeof o === 'object' && String(o.n) === key) as any;
  if (opt) return opt.label || opt.text || null;
  if (!/^\d+$/.test(key)) return null;
  const flat = Array.isArray(r.options) ? (r.options as unknown[])[Number(key) - 1] : undefined;
  if (typeof flat === 'string') return flat || null;
  return flat && typeof flat === 'object' ? ((flat as any).label ?? null) : null;
}

export function outcomeOf(r: Pick<CanonicalHistoryRow, 'answer' | 'status'>): HistoryApproval['outcome'] {
  if (r.answer === 'approve') return 'approved';
  if (r.answer === 'deny') return 'denied';
  if (['retired', 'discarded', 'cancelled', 'stale_target'].includes(r.status)) return 'retired';
  if (r.status === 'expired') return 'expired';
  return 'answered';
}

/** One history row -> the web item: the pending card's shape (normalizeCanonical, behind the W5 gate) plus how it
 *  ended. The label is read from the raw row, before the gate can blank a multi-part menu's options. */
export function normalizeHistory(r: CanonicalHistoryRow, capable: boolean): HistoryApproval {
  const base = normalizeCanonical(failsafeUnhydratedMultipart(r, capable));
  return {
    ...base,
    status: r.status,
    answered_at: r.answered_at || r.discarded_at || r.retired_at || null,
    answer: r.answer ?? null,
    answer_label: answerLabel(r),
    answer_text: r.answer_text ?? null,
    answered_by: { surface: r.answer_surface ?? null, label: r.answer_device ?? null },
    outcome: outcomeOf(r),
    ...(r.retired ? { retired: r.retired } : {}),
    ...(r.questionnaire ? { questionnaire: r.questionnaire, questions: r.questions ?? [] } : {}),
  };
}

export interface HistoryPage { rows: CanonicalHistoryRow[]; next_before: string | null; next_before_id: string | null }

/**
 * A page of history the caller may see. The operator: one read of `limit`. Anyone else: the rows whose asking
 * agent is in scope (canPrincipalSeeCard, the list's rule), filled from 200-row reads so a page is never short
 * because other agents' rows came first. Every read after the first continues from the last row read, by the
 * keyset cursor (ended, id), so rows ending on one stamp are never skipped. The returned cursor is the last row's
 * (ended, id) when the page is full, where the scan stopped after HISTORY_SCAN_PAGES reads, else both null.
 */
export async function readVisibleHistory(
  read: (q: HistoryQuery) => Promise<CanonicalHistoryRow[]>,
  q: HistoryQuery,
  visible: ((r: CanonicalHistoryRow) => boolean) | null,
): Promise<HistoryPage> {
  const pageSize = visible ? HISTORY_LIMIT_MAX : q.limit;
  const rows: CanonicalHistoryRow[] = [];
  const none = { next_before: null, next_before_id: null };
  let before = q.before ?? null;
  let beforeId = q.before ? (q.before_id ?? null) : null;
  for (let page = 0; page < HISTORY_SCAN_PAGES; page += 1) {
    const batch = await read({ ...q, limit: pageSize, before, before_id: beforeId });
    for (const r of batch) {
      if (visible && !visible(r)) continue;
      rows.push(r);
      if (rows.length === q.limit) return { rows, next_before: endedAt(r), next_before_id: endedAt(r) ? r.id : null };
    }
    if (batch.length < pageSize) return { rows, ...none };
    const last = batch[batch.length - 1];
    before = endedAt(last);
    beforeId = last.id;
    if (!before) return { rows, ...none };
  }
  return { rows, next_before: before, next_before_id: beforeId };
}

function weakEtag(json: string): string {
  const hash = createHash('sha1').update(json, 'utf8').digest('base64url').slice(0, 27);
  return `W/"${Buffer.byteLength(json).toString(16)}-${hash}"`;
}

/** If-None-Match names this tag (weak comparison, RFC 9110 §13.1.2), or is "*". */
function notModified(req: Request, etag: string): boolean {
  const inm = req.headers['if-none-match'];
  if (!inm) return false;
  const bare = (t: string) => t.trim().replace(/^W\//, '');
  return String(inm).split(',').some((t) => t.trim() === '*' || bare(t) === bare(etag));
}

async function sendHistory(req: Request, res: Response, who: Principal): Promise<void> {
  const parsed = parseHistoryQuery(req.query);
  if ('error' in parsed) { res.status(400).json({ error: parsed.error }); return; }
  const visible = isUnscopedAdmin(who) ? null : (r: CanonicalHistoryRow) => canPrincipalSeeCard(who, r.from_agent);
  let page: HistoryPage;
  try {
    page = await readVisibleHistory(readCanonicalHistory, parsed.q, visible);
  } catch (err: any) {
    console.error(`[approvals] history read failed: ${err?.message || err}`);
    res.status(503).json({ error: 'the answered history could not be read; try again' });
    return;
  }
  const capable = clientHydratesMultipart(req);
  const items = page.rows.map((r) => normalizeHistory(r, capable));
  const json = JSON.stringify({
    items, total: items.length, next_before: page.next_before, next_before_id: page.next_before_id,
  });
  const etag = weakEtag(json);
  res.set('ETag', etag);
  res.set('Cache-Control', 'private, no-cache');
  if (notModified(req, etag)) { res.status(304).end(); return; }
  res.type('application/json').send(json);
}

/** A list, plus the ids of its canonical cards (the only ones an answer route can act on). */
export interface ApprovalList { items: UnifiedApproval[]; total: number; canonicalIds: Set<string> }

/** Everything the operator sees, filtered by ?type, ?urgency and ?status. */
async function listItems(req: Request): Promise<ApprovalList> {
  const typeFilter = (req.query.type as string) || 'all';
  const urgencyFilter = req.query.urgency as string | undefined;
  const statusFilter = req.query.status as string | undefined;

  const items: UnifiedApproval[] = [];
  const canonicalIds = new Set<string>();

  // --- Learning proposals ---
  if (typeFilter === 'all' || typeFilter === 'learning') {
    let sql =
      'SELECT proposal_id, pattern_id, type, status, description, mechanism, risk_level, tldr, qa_verdict, sandbox_result, shaw_decision, created_at, updated_at, change_content, evidence FROM proposals';
    const conditions: string[] = [];
    const params: string[] = [];

    if (statusFilter === 'pending') {
      conditions.push("status IN ('pending_qa', 'pending_shaw')");
    } else if (statusFilter === 'resolved') {
      conditions.push("status IN ('approved', 'applied', 'rejected')");
    }

    if (conditions.length) sql += ' WHERE ' + conditions.join(' AND ');
    sql += ' ORDER BY created_at DESC';

    const proposals = queryDb(sql, params);
    for (const p of proposals) {
      const normalized = normalizeProposal(p);
      if (urgencyFilter && normalized.urgency !== urgencyFilter) continue;
      items.push(normalized);
    }
  }

  // --- Agent approvals (canonical approval_requests + frozen filesystem) ---
  if (typeFilter === 'all' || typeFilter === 'agent') {
    // Pending: canonical feed UNION filesystem residuals (§2.3 dual-read).
    if (!statusFilter || statusFilter === 'pending') {
      // W5: gate BEFORE normalizing — a multipart && !walk_complete row never
      // reaches the client raw (see gateMenuRowsForClient above).
      const canonical = gateMenuRowsForClient(await readCanonicalPendingCached(), req);
      // canonical WINS on collision — index its ids AND op_keys.
      const canonicalKeys = new Set<string>();
      for (const r of canonical) {
        canonicalKeys.add(r.id);
        canonicalIds.add(r.id);
        if (r.op_key) canonicalKeys.add(r.op_key);
        const normalized = normalizeCanonical(r);
        if (urgencyFilter && normalized.urgency !== urgencyFilter) continue;
        items.push(normalized);
      }
      for (const f of readDir(AGENT_PENDING)) {
        const data = readJSON(join(AGENT_PENDING, f));
        if (!data) continue;
        const fid = data.id || f.replace('.json', '');
        // Skip a filesystem row already represented canonically (post-backfill).
        if (canonicalKeys.has(fid) || (data.op_key && canonicalKeys.has(data.op_key))) continue;
        const normalized = normalizeAgentApproval(data, f);
        if (urgencyFilter && normalized.urgency !== urgencyFilter) continue;
        items.push(normalized);
      }
    }

    // Resolved: the read-only filesystem archive (§2.1 — retained, never written).
    if (!statusFilter || statusFilter === 'resolved') {
      for (const f of readDir(AGENT_RESOLVED)) {
        const data = readJSON(join(AGENT_RESOLVED, f));
        if (!data) continue;
        const normalized = normalizeAgentApproval(data, f);
        if (urgencyFilter && normalized.urgency !== urgencyFilter) continue;
        items.push(normalized);
      }
    }
  }

  // Sort all items by created_at descending
  items.sort(
    (a, b) =>
      new Date(b.created_at || 0).getTime() - new Date(a.created_at || 0).getTime()
  );

  return { items, total: items.length, canonicalIds };
}

/** What a principal may see of a list: the operator everything; anyone else only the pending
 *  CANONICAL cards whose asking agent is in scope (lib/approval-scope), i.e. exactly the cards its
 *  /:id guard lets it answer. No proposals, no archive, no filesystem residuals. */
export function scopeItems(
  list: ApprovalList,
  who: Parameters<typeof canPrincipalSeeCard>[0],
  resolveTags?: Parameters<typeof canPrincipalSeeCard>[2],
): { items: UnifiedApproval[]; total: number } {
  if (isUnscopedAdmin(who)) return { items: list.items, total: list.total };
  const items = list.items.filter((i) =>
    i.type === 'agent' && i.status === 'pending' && list.canonicalIds.has(i.id)
    && canPrincipalSeeCard(who, i.agent_id, resolveTags));
  return { items, total: items.length };
}

/** Stats of a scoped list, the shape GET /stats returns. */
export function statsOf(items: UnifiedApproval[]) {
  const stats = {
    by_type: { learning: 0, agent: 0, deployment: 0 },
    by_urgency: { low: 0, normal: 0, critical: 0 },
    by_status: { pending: 0, approved: 0, rejected: 0 },
    total: 0,
  };
  for (const i of items) {
    stats.by_type[i.type] += 1;
    stats.by_urgency[i.urgency] += 1;
    if (i.status === 'pending') stats.by_status.pending += 1;
    else if (i.status === 'approved') stats.by_status.approved += 1;
    else stats.by_status.rejected += 1;
  }
  stats.total = items.length;
  return stats;
}

// ---------------------------------------------------------------------------
// GET /api/approvals/unified/stats — counts by type and urgency
// ---------------------------------------------------------------------------

router.get('/stats', async (req: Request, res: Response) => {
  const who = principal(req);
  if (!who) { res.status(401).json({ error: 'unauthenticated' }); return; }
  if (!isUnscopedAdmin(who)) { res.json(statsOf(scopeItems(await listItems(req), who).items)); return; }

  const stats = {
    by_type: { learning: 0, agent: 0, deployment: 0 },
    by_urgency: { low: 0, normal: 0, critical: 0 },
    by_status: { pending: 0, approved: 0, rejected: 0 },
    total: 0,
  };

  // Learning proposals pending
  const proposalStats = queryDb(`
    SELECT
      COUNT(*) as total,
      SUM(CASE WHEN status IN ('pending_qa','pending_shaw') THEN 1 ELSE 0 END) as pending,
      SUM(CASE WHEN status IN ('approved','applied') THEN 1 ELSE 0 END) as approved,
      SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) as rejected,
      SUM(CASE WHEN risk_level = 'high' THEN 1 ELSE 0 END) as high_risk,
      SUM(CASE WHEN risk_level = 'low' THEN 1 ELSE 0 END) as low_risk
    FROM proposals
  `);

  if (proposalStats.length) {
    const ps = proposalStats[0];
    stats.by_type.learning = ps.total || 0;
    stats.by_status.pending += ps.pending || 0;
    stats.by_status.approved += ps.approved || 0;
    stats.by_status.rejected += ps.rejected || 0;
    stats.by_urgency.critical += ps.high_risk || 0;
    stats.by_urgency.low += ps.low_risk || 0;
    stats.by_urgency.normal +=
      (ps.total || 0) - (ps.high_risk || 0) - (ps.low_risk || 0);
  }

  // Agent approvals: canonical pending UNION filesystem residuals + archive.
  const canonical = await readCanonicalPendingCached();
  const canonicalKeys = new Set<string>();
  for (const r of canonical) {
    canonicalKeys.add(r.id);
    if (r.op_key) canonicalKeys.add(r.op_key);
    stats.by_type.agent += 1;
    stats.by_status.pending += 1;
    if (r.risk_level === 'high') stats.by_urgency.critical += 1;
    else if (r.risk_level === 'low') stats.by_urgency.low += 1;
    else stats.by_urgency.normal += 1;
  }

  const pendingFiles = readDir(AGENT_PENDING);
  const resolvedFiles = readDir(AGENT_RESOLVED);

  for (const f of pendingFiles) {
    const data = readJSON(join(AGENT_PENDING, f));
    if (!data) continue;
    const fid = data.id || f.replace('.json', '');
    if (canonicalKeys.has(fid) || (data.op_key && canonicalKeys.has(data.op_key))) continue;
    stats.by_type.agent += 1;
    stats.by_status.pending += 1;
    const u = data.urgency || data.priority || 'normal';
    if (u === 'critical') stats.by_urgency.critical++;
    else if (u === 'low') stats.by_urgency.low++;
    else stats.by_urgency.normal++;
  }

  for (const f of resolvedFiles) {
    const data = readJSON(join(AGENT_RESOLVED, f));
    if (!data) continue;
    stats.by_type.agent += 1;
    if (data.status === 'approved') stats.by_status.approved++;
    else stats.by_status.rejected++;
  }

  stats.total =
    stats.by_type.learning + stats.by_type.agent + stats.by_type.deployment;

  res.json(stats);
});

// ---------------------------------------------------------------------------
// POST /api/approvals/unified/:id/approve — approve any item
// ---------------------------------------------------------------------------

/**
 * The body of a refused approve / deny / answer. A task for you (kind 'human_task') takes done / cant / snooze, so an
 * Approve or Deny from a UI that only knows those two gets a readable reason naming the verbs and the dismiss, never
 * the gateway's bare "human_task verbs are done|cant|snooze" (operator order 2026-11-25: Deny on a commitment card
 * showed "400" and nothing else). Every other refusal keeps the gateway's own words and its `why`.
 */
export function refusalBody(result: AnswerResult, id: string, verb: string): Record<string, unknown> {
  const base: Record<string, unknown> = { error: result.error || 'answer refused', ...(result.why ? { why: result.why } : {}), id };
  if (/human_task verbs are/.test(String(result.error || ''))) {
    return {
      ...base,
      error: `This is a task for you, not an approval: ${verb} does not apply. Answer done, cant or snooze, or dismiss the card.`,
      kind: 'human_task',
      verbs: [...TASK_VERBS],
      dismiss: `/api/approvals/unified/${id}/dismiss`,
    };
  }
  return base;
}

/**
 * What the dismiss route tells the gateway. The surface is THIS route's word, `web`, pinned here (R7d: the web route
 * holds the authenticated session and asserts provenance itself; no client hint is read, not even `chat`, which the
 * answer path accepts as a hint: a dismiss has no server-side chat path to vouch for it). The reason is the one field
 * taken from the client: a trimmed string, capped at 500 characters. `by` is never read or sent; the gateway stamps
 * who from its bearer.
 */
export function dismissFieldsOf(body: unknown): DismissFields {
  const b = (body && typeof body === 'object' ? body : {}) as Record<string, unknown>;
  const out: DismissFields = { surface: 'web' };
  if (typeof b.reason === 'string' && b.reason.trim()) out.reason = b.reason.trim().slice(0, 500);
  return out;
}

router.post('/:id/approve', (req: Request, res: Response) => {
  const id = String(req.params.id);
  const reason = req.body?.reason || '';

  // Try learning proposal first (learning.db lifecycle — unchanged, §2.2).
  const proposals = queryDb(
    'SELECT proposal_id, status FROM proposals WHERE proposal_id = ?',
    [id]
  );

  if (proposals.length) {
    // Learning proposal — approve via Python bridge. Idempotent on the answer
    // side (INSERT OR IGNORE the rule; a double-approve applies the rule once).
    const result = execDb(
      `import sqlite3, json, sys\nfrom datetime import datetime, timezone\n` +
        `db = sqlite3.connect("${DB_PATH}", timeout=5)\n` +
        `db.execute("PRAGMA journal_mode=WAL")\n` +
        `now = datetime.now(timezone.utc).isoformat()\n` +
        `proposal_id = sys.argv[1]\n` +
        `reason = sys.argv[2]\n` +
        `p = db.execute("SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()\n` +
        `if not p:\n` +
        `    print(json.dumps({"error": "not found"}))\n` +
        `    sys.exit(0)\n` +
        `db.execute("UPDATE proposals SET status = 'approved', shaw_decision = 'approved', shaw_timestamp = ?, updated_at = ? WHERE proposal_id = ?", (now, now, proposal_id))\n` +
        `rule_id = "rule_" + proposal_id.replace("prop_", "")\n` +
        `db.execute("INSERT OR IGNORE INTO rules (rule_id, proposal_id, status, description, mechanism, rule_text, channel_scope, applied_at) VALUES (?, ?, 'probationary', ?, ?, ?, '*', ?)", (rule_id, proposal_id, p[4] if len(p) > 4 else '', p[7] if len(p) > 7 else '', p[8] if len(p) > 8 else '', now))\n` +
        `db.execute("UPDATE proposals SET status = 'applied', applied_at = ? WHERE proposal_id = ?", (now, proposal_id))\n` +
        `db.commit()\n` +
        `db.close()\n` +
        `print(json.dumps({"approved": True, "rule_id": rule_id, "id": proposal_id}))`,
      [String(id), String(reason || '')]
    );

    if (result?.error && result.error !== 'not found') {
      res.status(500).json({ error: 'Failed to approve learning proposal', detail: result.error });
      return;
    }
    res.json({ status: 'approved', type: 'learning', ...result });
    return;
  }

  // Agent approval -> CANONICAL answer (record_answer -> fire_resume). No more
  // filesystem move, no more queue/inbox side-channel; watch/iOS resolve too.
  const result = canonicalAnswer(id, 'approve', undefined, undefined, { surface: req.body?.surface, peer: answerPeer(req), chatSeat: req.body?.chat_seat });
  if (result.ok && result.applied) {
    res.json({ status: 'approved', type: 'agent', id });
    return;
  }
  if (result.ok && result.applied === false) {
    // Unknown/already-answered canonical id, and not a proposal. A residual
    // filesystem-only row can't be answered canonically until the R7 backfill.
    res.status(404).json({ error: `Approval item '${id}' not found in the canonical store` });
    return;
  }
  res.status(answerRefusalStatus(result)).json(refusalBody(result, id, 'approve'));
});

// ---------------------------------------------------------------------------
// POST /api/approvals/unified/:id/deny — deny any item (reason required)
// ---------------------------------------------------------------------------

router.post('/:id/deny', (req: Request, res: Response) => {
  const id = String(req.params.id);
  const reason = req.body?.reason;

  if (!reason || typeof reason !== 'string' || !reason.trim()) {
    res.status(400).json({ error: 'reason is required when denying an approval' });
    return;
  }

  // Try learning proposal first (learning.db lifecycle — unchanged).
  const proposals = queryDb(
    'SELECT proposal_id, status FROM proposals WHERE proposal_id = ?',
    [id]
  );

  if (proposals.length) {
    const result = execDb(
      `import sqlite3, json, sys\n` +
        `from datetime import datetime, timezone\n` +
        `db = sqlite3.connect("${DB_PATH}", timeout=5)\n` +
        `db.execute("PRAGMA journal_mode=WAL")\n` +
        `now = datetime.now(timezone.utc).isoformat()\n` +
        `proposal_id = sys.argv[1]\n` +
        `reason = sys.argv[2]\n` +
        `db.execute("UPDATE proposals SET status = 'rejected', shaw_decision = 'rejected', shaw_timestamp = ?, rejection_reason = ?, updated_at = ? WHERE proposal_id = ?", (now, reason, now, proposal_id))\n` +
        `db.commit()\n` +
        `db.close()\n` +
        `print(json.dumps({"rejected": True, "id": proposal_id}))`,
      [String(id), String(reason)]
    );

    if (result?.error) {
      res.status(500).json({ error: 'Failed to deny learning proposal', detail: result.error });
      return;
    }
    res.json({ status: 'rejected', type: 'learning', reason, ...result });
    return;
  }

  // Agent approval -> CANONICAL answer, carrying the reason as the note text.
  const result = canonicalAnswer(id, 'deny', reason, undefined, { surface: req.body?.surface, peer: answerPeer(req), chatSeat: req.body?.chat_seat });
  if (result.ok && result.applied) {
    res.json({ status: 'rejected', type: 'agent', id, reason });
    return;
  }
  if (result.ok && result.applied === false) {
    res.status(404).json({ error: `Approval item '${id}' not found in the canonical store` });
    return;
  }
  res.status(answerRefusalStatus(result)).json(refusalBody(result, id, 'deny'));
});

// ---------------------------------------------------------------------------
// POST /api/approvals/unified/:id/answer — kind='menu' option/free-text
// answer (V3: options-are-actions + universal Respond). Routes through the
// SAME canonicalAnswer() -> approval.py answer -> watch_gateway.apply_answer
// state machine approve/deny already use; no new answer/validation logic is
// introduced here (A1/A2/A3 are enforced entirely in apply_answer). A1: valid
// if EITHER option_n or answer_text is present; A2: both may be sent
// together; A3 is a CLIENT-side (React) merge-preserve concern, not this
// route's — it forwards whatever the client submits.
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// GET /api/approvals/unified/:id/card — one canonical card in ANY state (waiting, answered, dismissed…), for a
// reference to it in a message: the dashboard draws a chip for the id and opens the card from this. Read-only;
// scoped like every /:id route (an agent caller sees only its own pending cards). Takes the short id too
// (SHORT_CARD_ID): the body is the same, card.id is the FULL id; 409 { error, ids } when more than one card has that head.
// ---------------------------------------------------------------------------

router.get('/:id/card', async (req: Request, res: Response) => {
  const id = String(req.params.id);
  try {
    // Loaded here, not at the top: lib/db opens tasks.db on import, and this router is imported by tests.
    const { queryDb: tasksDb } = await import('../lib/db.js');
    const { cardLookup, snoozedUntilSelect } = await import('./agents.js');
    // A snoozed task opened from a reference must say so (and offer no second Snooze), as in the chat.
    const snoozed = snoozedUntilSelect(tasksDb);
    // evidence (for the card's link) only when the column exists: a missing column empties the whole SELECT.
    const evidenceCol = (tasksDb(`SELECT name FROM pragma_table_info('approval_requests')`) as { name: string }[])
      .some((c) => c.name === 'evidence') ? ', evidence' : '';
    // A short id: GLOB on its literal head walks the id index; the head is hex, so it holds no GLOB metacharacters.
    const short = SHORT_CARD_ID.test(id);
    let rows = tasksDb(
      `SELECT id, from_agent, kind, status, question, summary, options, menu, risk_level, reversibility, answer,
              answer_text, option_n, answered_by, answer_surface, answer_device, created_at, answered_at,
              expires_at, retired_at, superseded_by, resumed_at, op_key, origin${evidenceCol}${snoozed}
         FROM approval_requests WHERE ${short ? `id GLOB ? ORDER BY id LIMIT ${SHORT_ID_MAX_IDS + 1}` : 'id = ? LIMIT 1'}`,
      [short ? `${id}_*` : id]) as any[];
    // A scoped caller passed the scope check on the ONE pending card in its scope with this head (pendingAgentOf);
    // any other card with the head is outside what it may see by full id, so it is not counted and never named.
    if (short && !isUnscopedAdmin(principal(req))) rows = rows.filter((r) => r.status === 'pending');
    if (!rows.length) { res.status(404).json({ error: `Approval item '${id}' not found in the canonical store` }); return; }
    if (rows.length > 1) {
      res.status(409).json({ error: `More than one card has the id '${id}'`,
        ids: rows.slice(0, SHORT_ID_MAX_IDS).map((r) => r.id), more: rows.length > SHORT_ID_MAX_IDS });
      return;
    }
    res.json({ card: cardLookup(rows[0], Date.now(), clientConnects(req)) });
  } catch (err: any) {
    res.status(500).json({ error: 'Failed to read the card', detail: String(err?.message || err) });
  }
});

/** Grant scopes that change one agent only; every other scope (fleet, role, project, or none) is wide. */
const NARROW_GRANT_SCOPES = new Set(['session', 'agent']);

/**
 * Picks that change more than one agent need an admin: an unscoped principal that is also an admin of the install
 * (installRole; without an authenticating proxy every principal is the unscoped operator, so the principal alone is
 * no check). Option 4 on a gate card (menu.bridge.kind 'gate') is "allow for all agents" (a fleet grant), and
 * Confirm (option 1) on a grant proposal (kind 'gate_grant') whose bridge scope is fleet, role or project
 * activates a grant for many agents. Anyone else gets this refusal and the card stays pending. Pure, for the
 * answer route and its tests.
 */
export function gateOptionRefusal(
  row: Pick<CanonicalRow, 'menu'> | null | undefined,
  optionN: string | undefined,
  p: Principal | null,
  role: InstallRole = 'member',
): { error: string } | null {
  const n = String(optionN ?? '').trim();
  const bridge: any = row?.menu?.bridge;
  const wide = (bridge?.kind === 'gate' && n === '4')
    // A grant proposal whose scope is missing or unknown counts as wide (the safe side, as in the gateway).
    || (bridge?.kind === 'gate_grant' && n === '1' && !NARROW_GRANT_SCOPES.has(String(bridge?.scope ?? '')));
  if (!wide) return null;
  return isUnscopedAdmin(p) && role === 'admin' ? null : { error: 'all_agents_needs_admin' };
}

/** A task for you's verbs (kind 'human_task', `approval.py human-task`): the only answers the gateway takes on such a
 *  card, and only on such a card (watch_gateway.apply_answer). */
export const TASK_VERBS = ['done', 'cant', 'snooze'] as const;

/** A task verb from the answer body ({ answer: 'done' | 'cant' | 'snooze', answer_text? }), or null for any other body
 *  (an option / free-text answer). Pure, for the route and its tests. */
export function taskVerbOf(body: unknown): { verb: (typeof TASK_VERBS)[number]; text?: string } | null {
  const b = (body && typeof body === 'object' ? body : {}) as Record<string, unknown>;
  const verb = typeof b.answer === 'string' ? b.answer.trim().toLowerCase() : '';
  if (!(TASK_VERBS as readonly string[]).includes(verb)) return null;
  const text = typeof b.answer_text === 'string' && b.answer_text.trim() ? b.answer_text.trim() : undefined;
  return { verb: verb as (typeof TASK_VERBS)[number], ...(text ? { text } : {}) };
}

// ---------------------------------------------------------------------------
// POST /api/approvals/unified/:id/reopen — reopen a card friday answered by voice ({ why? }). The person's act: an
// admin of the install only (a partner or member never reopens the owner's answer). The core refuses a tap answer,
// a gate card, a settled ledger row and any agent caller; its 423 is never 409 ("already answered" on the web).
// ---------------------------------------------------------------------------

router.post('/:id/reopen', (req: Request, res: Response) => {
  const id = String(req.params.id);
  if (!(isUnscopedAdmin(principal(req)) && installRole(req) === 'admin')) {
    res.status(403).json({ error: 'Only the owner can reopen a voice answer.', id });
    return;
  }
  const out = canonicalVoiceReopen(id, req.body?.why, answerPeer(req));
  res.status(out.status).json(out.body);
});

router.post('/:id/answer', (req: Request, res: Response) => {
  const id = String(req.params.id);
  // A task for you answers with its own verb (Done / Can't / Snooze), its words as the note: { answer, answer_text? }.
  // It carries no option, so the admin check below never applies to it. The gateway refuses these verbs on any other
  // card, and every other answer on a task, so no card check is repeated here.
  const task = taskVerbOf(req.body);
  const optionN = !task && req.body?.option_n != null ? String(req.body.option_n) : undefined;
  const answerText = typeof req.body?.answer_text === 'string' ? req.body.answer_text : undefined;

  if (!task && !optionN && !answerText) {
    res.status(400).json({ error: 'option_n or answer_text is required' }); // A1
    return;
  }

  // A pick that changes more than one agent (a gate card's option 4, Confirm on a fleet/role/project grant
  // proposal) needs an admin; checked before anything is answered.
  // An admin is never refused, so the card is only read (a python shell-out) for anyone else.
  const caller = principal(req);
  const role = installRole(req);
  if (optionN && (optionN.trim() === '4' || optionN.trim() === '1') && !(isUnscopedAdmin(caller) && role === 'admin')) {
    // Fail closed: when the pending cards cannot be read, nobody but an admin may pick 1 or 4 right now.
    const rows = readCanonicalPendingOrNull();
    if (!rows) { res.status(503).json({ error: 'cards_unreadable', id }); return; }
    const refusal = gateOptionRefusal(rows.find((r) => r.id === id), optionN, caller, role);
    if (refusal) { res.status(403).json(refusal); return; }
  }

  let result: ReturnType<typeof canonicalAnswer>;
  if (task) result = canonicalAnswer(id, task.verb, task.text, undefined, { surface: req.body?.surface, peer: answerPeer(req), chatSeat: req.body?.chat_seat });
  else result = canonicalAnswer(id, 'option', undefined, { optionN, answerText }, { surface: req.body?.surface, peer: answerPeer(req), chatSeat: req.body?.chat_seat });
  // A snooze records nothing (applied false) and the task stays waiting: it is not "not found".
  if (task && result.ok && result.snoozed) {
    res.json({ status: 'snoozed', type: 'agent', id });
    return;
  }
  // A write-in that is a question (watch_gateway._is_card_question): nothing was answered; the card stays waiting and
  // his words went to its author. Not "not found".
  if (!task && result.ok && result.asked) {
    res.json({ status: 'asked', type: 'agent', id, sent_to: result.sent_to ?? null });
    return;
  }
  if (result.ok && result.applied) {
    res.json(task ? { status: 'answered', type: 'agent', id, answer: task.verb }
      : { status: 'answered', type: 'agent', id, option_n: optionN, answer_text: answerText });
    return;
  }
  if (result.ok && result.applied === false) {
    res.status(404).json({ error: `Approval item '${id}' not found in the canonical store` });
    return;
  }
  res.status(answerRefusalStatus(result)).json({ error: result.error || 'answer refused', ...(result.why ? { why: result.why } : {}), id });
});

// ---------------------------------------------------------------------------
// POST /api/approvals/unified/:id/dismiss — close a pending card of ANY kind without an answer (the card's ✕):
// approval, task for you (human_task / commitment), menu. Optional body { reason }: the reason and this route's
// surface (web) go onto the card's history line and into the author's notice; who dismissed is the gateway's word
// from its bearer (dismissFieldsOf). A menu that is on an agent's screen comes back 423 with a readable error
// (Escape via /api/agents/:id/agent-key closes the pane's menu and the card together). The gateway's discard does the
// work (history + a "don't keep waiting" note to the agent); see lib/approval-dismiss.ts. Scoped like every /:id route
// by approvalScopeParam above.
// ---------------------------------------------------------------------------

router.post('/:id/dismiss', async (req: Request, res: Response) => {
  const { status, body } = await dismissCard(String(req.params.id), defaultDismissDeps(), dismissFieldsOf(req.body));
  res.status(status).json(body);
});

export default router;
