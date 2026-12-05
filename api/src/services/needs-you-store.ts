/**
 * needs-you-store.ts — the one per-agent record of what is waiting on the operator.
 *
 * Built from the same sources the dashboard already shows, so the rail, the 99+ badge,
 * the notification bell and GET /api/agents cannot disagree:
 *   approvals  pending unified cards (canonical approval.py pending + filesystem residuals)
 *   menus      a pending on-screen decision/menu we actually computed (not a guessed false)
 *   questions  pending questionnaires this agent filed (gateway /questionnaires from_agent)
 *   inbox      queue/inbox file count — the existing rail 99+ badge
 *   other      detector waiting/stranded/queued when it is not already a menu
 *   total      sum of the five
 *
 * The status-stream poller updates this atomically and pushes diffs; GET /api/agents reads it.
 */
import fs from 'fs';
import path from 'path';
import { readCanonicalPendingAsync } from '../routes/_canonical-approvals.js';
import { getInboxCounts } from './state-reader.js';
import { dataDir } from '../lib/config.js';
import { readGatewayToken } from '../lib/gateway-token.js';
import { gatewayUrl } from '../lib/gateway-url.js';

export interface NeedsYouCounts {
  approvals: number;
  menus: number;
  questions: number;
  inbox: number;
  other: number;
  total: number;
}

export function emptyNeedsYou(): NeedsYouCounts {
  return { approvals: 0, menus: 0, questions: 0, inbox: 0, other: 0, total: 0 };
}

export function buildNeedsYou(parts: Partial<NeedsYouCounts>): NeedsYouCounts {
  const c: NeedsYouCounts = {
    approvals: Math.max(0, parts.approvals ?? 0),
    menus: Math.max(0, parts.menus ?? 0),
    questions: Math.max(0, parts.questions ?? 0),
    inbox: Math.max(0, parts.inbox ?? 0),
    other: Math.max(0, parts.other ?? 0),
    total: 0,
  };
  c.total = c.approvals + c.menus + c.questions + c.inbox + c.other;
  return c;
}

/** Things that belong in the Needs-you section (inbox is a badge, not a section mover on its own). */
export function needsYouActionable(c: NeedsYouCounts | undefined | null): boolean {
  if (!c) return false;
  return c.approvals + c.menus + c.questions + c.other > 0;
}

export function needsYouEqual(a: NeedsYouCounts | undefined, b: NeedsYouCounts | undefined): boolean {
  if (!a && !b) return true;
  if (!a || !b) return false;
  return a.approvals === b.approvals && a.menus === b.menus && a.questions === b.questions
    && a.inbox === b.inbox && a.other === b.other && a.total === b.total;
}

const DETECTOR_NEEDS = new Set([
  'waiting', 'waiting_permission', 'stranded', 'stranded_input', 'queued', 'queued_input',
]);

export function detectorNeedsYou(state: string | undefined): boolean {
  return !!state && DETECTOR_NEEDS.has(state);
}

// ── counts from existing stores (cached so the 1s poller does not shell approval.py every tick) ──

const APPROVAL_TTL_MS = 5_000;
const QUESTIONS_TTL_MS = 10_000;

let approvalCache: { at: number; by: Record<string, number> } = { at: 0, by: {} };
let questionsCache: { at: number; by: Record<string, number> } = { at: 0, by: {} };

function add(by: Record<string, number>, id: string | null | undefined, n = 1) {
  if (!id) return;
  by[id] = (by[id] ?? 0) + n;
}

function pendingDir(): string {
  return path.join(process.env.ORCHESTRA_DIR || dataDir(), 'state', 'approvals', 'pending');
}

function collectApprovals(rows: Array<{ id?: string; op_key?: string | null; status?: string; from_agent?: string }> | null | undefined): Record<string, number> {
  const by: Record<string, number> = {};
  const seen = new Set<string>();
  try {
    for (const r of rows ?? []) {
      if (r.status && r.status !== 'pending') continue;
      if (r.id) seen.add(r.id);
      if (r.op_key) seen.add(r.op_key);
      add(by, r.from_agent);
    }
  } catch { /* filesystem residuals still count */ }
  try {
    const dir = pendingDir();
    for (const f of fs.readdirSync(dir)) {
      if (!f.endsWith('.json')) continue;
      try {
        const data = JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8'));
        const fid = String(data.id || f.replace(/\.json$/, ''));
        if (seen.has(fid) || (data.op_key && seen.has(data.op_key))) continue;
        const st = data.status || 'pending';
        if (st && st !== 'pending') continue;
        add(by, data.agent_id || data.from_agent);
      } catch { /* skip a broken residual */ }
    }
  } catch { /* no pending dir */ }
  return by;
}

let approvalRefresh: Promise<void> | null = null;

function scheduleApprovalRefresh(): void {
  if (approvalRefresh) return;
  approvalRefresh = (async () => {
    try {
      const rows = await readCanonicalPendingAsync();
      approvalCache = { at: Date.now(), by: collectApprovals(rows) };
    } catch { /* keep last good counts */ }
    finally { approvalRefresh = null; }
  })();
}

/** Pending unified-approval cards per agent, same union the Approvals page and the bell use.
 *  Never blocks the event loop: serves the last count and refreshes in the background. */
export function countPendingApprovalsByAgent(now = Date.now()): Record<string, number> {
  if (now - approvalCache.at >= APPROVAL_TTL_MS) scheduleApprovalRefresh();
  return approvalCache.by;
}

export function countInboxByAgent(): Record<string, number> {
  try { return getInboxCounts(); } catch { return {}; }
}

async function fetchQuestionnaires(): Promise<Record<string, number>> {
  const token = readGatewayToken();
  if (!token) return {};
  const url = gatewayUrl() + '/questionnaires';
  try {
    const r = await fetch(url, { headers: { Authorization: `Bearer ${token}` }, signal: AbortSignal.timeout(4000) });
    if (!r.ok) return {};
    const body = await r.json() as { questionnaires?: Array<{ status?: string; from_agent?: string; created_by?: string; agent_id?: string }> };
    const by: Record<string, number> = {};
    for (const q of body.questionnaires || []) {
      if ((q.status || 'pending') !== 'pending') continue;
      add(by, q.from_agent || q.created_by || q.agent_id);
    }
    return by;
  } catch { return {}; }
}

export async function countPendingQuestionsByAgent(now = Date.now()): Promise<Record<string, number>> {
  if (now - questionsCache.at < QUESTIONS_TTL_MS) return questionsCache.by;
  const by = await fetchQuestionnaires();
  questionsCache = { at: now, by };
  return by;
}

/** Last fetched questionnaire counts, without a gateway round-trip (possibly empty if never fetched). */
export function peekPendingQuestionsByAgent(): Record<string, number> {
  return questionsCache.by;
}

export function lookupCount(by: Record<string, number>, ...ids: Array<string | undefined>): number {
  for (const id of ids) {
    if (id && by[id]) return by[id];
  }
  return 0;
}

// ── in-memory store, keyed by agent id and tmux session ──

const store = new Map<string, NeedsYouCounts>();

export function rememberNeedsYou(ids: string[], counts: NeedsYouCounts): void {
  for (const id of ids) {
    if (id) store.set(id, counts);
  }
}

export function getNeedsYou(id: string | undefined): NeedsYouCounts | undefined {
  if (!id) return undefined;
  return store.get(id);
}

export function allNeedsYou(): Map<string, NeedsYouCounts> {
  return store;
}

export function replaceNeedsYou(next: Map<string, NeedsYouCounts>): void {
  store.clear();
  for (const [k, v] of next) store.set(k, v);
}
