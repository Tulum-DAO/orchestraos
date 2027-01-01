import { Router, type Request, type Response } from 'express';
import { writeFileSync, mkdirSync, existsSync, appendFileSync, readdirSync, readFileSync } from 'fs';
import { join } from 'path';
import { execFile, execFileSync } from 'child_process';
import { getRegistry, getAllAgentStates, getAgentState, getInboxCounts } from '../services/state-reader.js';
import { registeredAgent, promptPathFor, inboxDirFor, isSafeAgentId } from '../lib/agentPaths.js';

// The prompt routes' own root, unchanged from before (they never used state-reader's data dir).
// Seat prompts are CODE (prompts/<id>.md in the checkout, read by spawn-agent.sh and seats.py), not data.
const PROMPT_ORCH = () => process.env.ORCHESTRA_ROOT || CODE_ROOT;   // read per call: tests point it at a temp tree
import { getTmuxSessionNamesAsync, paneCommandAsync } from '../services/tmux-monitor.js';
import { getUnifiedAgentStatus, spawnAgent, killAgent, getMacStatus, getMacSessionsCache, isThisHost } from '../services/cross-machine.js';
import { logInteraction } from '../services/learning.js';
import { isTranscriptActive } from '../services/transcript-activity.js';
import { getDetectorStates, detectorCacheAgeMs, detectorSnapshotAt, classifyNoSession, noteMenuAnswered, waitingFor, type DetectorStatus } from '../services/agent-status.js';
import { isCutoverActive, getCanonicalAgents, canonicalTmuxSession, getGenerationCounts, getGenerations } from '../services/identity-store-reader.js';
import { buildCanonicalIndex, supersededBy, rootHasAnotherHead, type CanonicalIndex } from '../services/rotation-leftovers.js';
import { hierarchyFieldsFor } from './agentHierarchy.js';
import { applyIdentityPrecedence, resolveMachineAndLiveness, discoverUnregistered, baseAgentId } from './agents-identity.js';
import { loadConfig, dataDir } from '../lib/config.js';
import { readGatewayToken } from '../lib/gateway-token.js';
import { injectRefusalReply, wantsHeld, type GatewayInjectReply } from '../lib/injectReply.js';
import { createPaneNotes } from '../lib/stoppedPaneNote.js';
import { resolveSpecialKey } from '../lib/special-keys.js';
import { actingAgent, principal, installRole, changedBy, tailscaleLogin } from '../lib/principal.js';
import { agentScopeParam, canPrincipalSeeAgent } from '../lib/agent-scope.js';
import { CODE_ROOT } from '../lib/codeRoot.js';
import { decorateIdentity, readSeatNames } from '../lib/agentIdentity.js';
import { readPins, writePins, cleanPins } from '../lib/agentPins.js';
import { readPrefs, writePrefs, cleanPrefsChange, isAgentId } from '../lib/agentPrefs.js';
import { readSeatSettings, writeSeatSettings, cleanSettingsChange, seatHistory, seatRotates, seatCanCompactNow } from '../lib/seatSettings.js';
import { getProjectsKnowledge } from '../services/state-reader.js';
import { gatewayUrl } from '../lib/gateway-url.js';
import { gatewayChips } from '../lib/gatewayChips.js';
import { getNeedsYou, needsYouActionable, buildNeedsYou, detectorNeedsYou, countPendingApprovalsByAgent, countInboxByAgent, peekPendingQuestionsByAgent, lookupCount } from '../services/needs-you-store.js';
import { sessionFor, held, deliverNow, defaultDeliverNowDeps } from '../lib/deliverNow.js';
import { handleSendNowByClientId, defaultAgentSendNowDeps, defaultSendLedgerDeps } from './agent-send.js';
import { MODEL_PUT_TIMEOUT_MS, parseModelPut } from '../lib/agentModelPut.js';
import { headlessSeats } from '../services/status-stream.js';
import { headlessInDev, paneHoldsSupervisor, PANE_IS_SUPERVISOR } from '../lib/paneGuard.js';
import { agentCallGoesToSeat, agentCallSwitch, liveEngine, writeAgentCallSwitch } from '../lib/agentCallGate.js';
import { recordSettingChange } from '../lib/settingsLog.js';
import { headlessStep, stepFromProbe, streamStep } from '../services/live-step.js';
import { previews } from '../services/last-preview.js';
import { rowLink, cleanSecretMenu } from '../lib/cardLink.js';
import { rowJob } from '../lib/cardJob.js';
import { clientConnects, connectRow } from '../lib/connectCard.js';

function macSshTarget(): string {
  const cfg = loadConfig();
  return `${cfg.macSshUser}@${cfg.macTailscaleIp}`;
}

// Merge canonical v2 detector truth (agent-state-truth 2026-08-09) into an
// agent row. The self-reported state blob is kept as self_reported_status;
// `status` becomes the detector state so the web dashboard and the iOS app
// read the SAME truth source.
function mergeDetector(agent: AgentEntry, d: DetectorStatus | undefined): void {
  if (!d) return;
  agent.self_reported_status = agent.status;
  agent.status = d.state;
  agent.status_source = 'detector';
  agent.activity = d.activity || '';
  // Corroboration, not override: the detector wins whenever it sees work. It only gets
  // second-guessed in the one direction it was provably wrong on 2026-09-29 — reporting
  // idle for every seat at once, including seats mid-turn. A transcript being appended to
  // right now is direct evidence of an open turn, so trust that over an idle verdict.
  // status_source records which signal actually decided, so a wrong answer is traceable
  // to its source rather than blamed on "the dashboard".
  if (d.state === 'idle' && isTranscriptActive(agent.id)) {
    agent.status = 'working';
    agent.status_source = 'transcript';
    agent.activity = 'Working (transcript active; detector reported idle)';
  }
  agent.tool = d.tool || '';
  applyContextPct(agent, d.context_pct);
  agent.confidence = d.confidence;
  agent.state_age_s = d.state_age_s;
  if (d.state_source) agent.state_source = d.state_source;
  if (d.stranded) agent.stranded = d.stranded;
  // pending_menu (spec 2026-08-10-interleaving-and-decision-options §2): the ONE
  // detector truth for "a real decision is waiting" — replaces the client-side
  // pane-scrape (agentActivity.ts trailing-? heuristic, the operator's stale-blue class).
  // Additive + nullable; list rows also get a boolean has_pending_menu for chips/
  // badges (full menu object still rides for the detail fetch / OptionsCard).
  agent.pending_menu = (d.pending_menu as any) ?? null;
  // Agree with the stream / store: the gateway's boolean counts even when the screen was not fetched.
  agent.has_pending_menu = !!(d.pending_menu || d.has_pending_menu);
  // 'waiting_permission' is the detector's state for ANY dialog held on screen, a question menu included; this says
  // which, so no client reads a question as a permission prompt (recording 12-03 10:21, gm msg_1c44be46).
  agent.waiting_for = waitingFor(d);
  agent.cpu = (d.process as any)?.cpu;
  agent.tmux_alive = true;
  agent.alive = true;
}

/** A retired past generation (the <root>-gen<N> row a later generation leaves in the registry): never listed, so the
 *  agents list shows one row per seat and never a "Not running" ghost, as the gateway's /agents leaves it out. Any
 *  lineage, not only test ones. A retired test seat is a throwaway and goes too. Never hides a row that is alive, a
 *  canonical root or a root's live head, and only when its root is itself in the registry: the "never hide the only
 *  agent answering for its root" rule. `alive` is the row's resolved liveness, as supersededBy takes it. */
export function isGenerationLeftover(args: {
  id: string;
  def: Record<string, unknown>;
  defs: Record<string, Record<string, unknown>>;
  alive: boolean;
  index: CanonicalIndex | null;
}): boolean {
  const { id, def, defs, alive, index } = args;
  if (String(def?.status || '') !== 'retired') return false;
  if (index && (index.roots.has(id) || index.sessions.has(id))) return false;
  const rootId = typeof def.lineage_root === 'string' ? def.lineage_root : '';
  // An alive retired generation stays listed only while nothing else answers for its root: once the
  // root has a different canonical live head, the still-running predecessor pane is a leftover.
  if (alive && !(index && rootHasAnotherHead(id, rootId || null, index))) return false;
  if (def.test === true) return true;
  const root = rootId && rootId !== id ? defs[rootId] : undefined;
  return !!root && root !== def;
}

/** Is this registry row left out of GET / — a parked rotation leftover (supersededBy) or a retired past generation?
 *  One predicate so the list, its counts and the tests cannot disagree. The /:id routes, /:id/generations and
 *  revive never consult it: a hidden row is still addressable by id. */
export function hiddenFromListing(args: {
  id: string;
  def: Record<string, unknown>;
  defs: Record<string, Record<string, unknown>>;
  alive: boolean;
  index: CanonicalIndex | null;
}): boolean {
  const { id, def, alive, index } = args;
  return !!supersededBy({ id, defStatus: def.status as string | undefined, alive, index })
    || isGenerationLeftover(args);
}

const router = Router();

// Short in-memory cache for GET / — the list is expensive (registry + state files + identity),
// and the dashboard used to poll it every 3s. Live status now arrives on /api/status/stream;
// this cache stops overlapping polls from repeating the same work. Keyed by principal so
// a scoped user can never be served another person's list.
const AGENTS_LIST_TTL_MS = 2500;
const agentsListCache = new Map<string, ListCacheHit>();
type ListCacheHit = { at: number; snapshotAt: number; body: unknown };
/** A cached list serves only inside its TTL AND while the gateway snapshot it was built from is still the current
 *  one: the stream poller reads the gateway every second, and a list from the older read showed a seat idle for
 *  seconds after its turn began (rail gap, gm msg_725d0287). */
export function listCacheServes(hit: ListCacheHit, now: number, snapshotAt: number): boolean {
  return now - hit.at <= AGENTS_LIST_TTL_MS && hit.snapshotAt === snapshotAt;
}
function agentsListCacheKey(req: Request): string {
  const p = principal(req);
  if (!p) return 'anon';
  const scope = Array.isArray(p.allowedAgents) ? p.allowedAgents.slice().sort().join(',') : String(p.allowedAgents);
  return `${p.username}|${p.role}|${scope}|${p.clientScope || ''}`;
}
function peekAgentsList(req: Request): unknown | null {
  const hit = agentsListCache.get(agentsListCacheKey(req));
  if (!hit) return null;
  if (!listCacheServes(hit, Date.now(), detectorSnapshotAt())) { agentsListCache.delete(agentsListCacheKey(req)); return null; }
  return hit.body;
}
/** snapshotAt: the gateway snapshot stamp taken BEFORE the list was built, so a read that lands mid-build is newer. */
function rememberAgentsList(req: Request, body: unknown, snapshotAt: number): void {
  agentsListCache.set(agentsListCacheKey(req), { at: Date.now(), snapshotAt, body });
}

// Last known context % per id/session, so a later detector row that omits it cannot wipe the figure.
const lastContextPct = new Map<string, string>();
function applyContextPct(agent: AgentEntry, incoming?: string): void {
  const keys = [agent.tmux_session, agent.id].filter((k): k is string => !!k);
  const next = incoming && String(incoming).trim() ? String(incoming) : '';
  if (next) {
    for (const k of keys) lastContextPct.set(k, next);
    agent.context_pct = next;
    return;
  }
  const kept = keys.map((k) => lastContextPct.get(k)).find((v) => !!v);
  if (kept) agent.context_pct = kept;
}

// Last-message times for identity decoration: never run sync sqlite on the request path once warm.
async function readLastMessages(): Promise<Map<string, string>> {
  const { queryDb } = await import('../lib/db.js');
  const last = queryDb<{ a: string; t: string }>(
    'SELECT a, MAX(t) AS t FROM (SELECT from_agent AS a, created_at AS t FROM messages '
    + 'UNION ALL SELECT to_agent AS a, created_at AS t FROM messages) GROUP BY a');
  return new Map(last.map((r) => [r.a, r.t]));
}
let lastMessageCache: Map<string, string> | null = null;
let lastMessageRefresh: Promise<void> | null = null;
function scheduleLastMessageRefresh(): void {
  if (lastMessageRefresh) return;
  lastMessageRefresh = (async () => {
    try {
      await new Promise<void>((r) => setImmediate(r));
      lastMessageCache = await readLastMessages();
    } catch { /* keep last */ }
    finally { lastMessageRefresh = null; }
  })();
}
// The first list after a start reads in the route (cold cache): an empty map would sort every project group as silent.
async function lastMessages(): Promise<Map<string, string>> {
  if (!lastMessageCache) {
    try { lastMessageCache = await readLastMessages(); } catch { return new Map(); }
    return lastMessageCache;
  }
  scheduleLastMessageRefresh();
  return lastMessageCache;
}

// What a stopped seat's pane is running, from a short cache refreshed in the background (lib/stoppedPaneNote.ts).
const paneNotes = createPaneNotes(paneCommandAsync);

// Every /:id route on this router is scoped to the caller's principal — the same rule GET /
// applies (lib/agent-scope.ts). Registered as a param handler so a /:id route added later is
// scoped without anyone remembering to; an out-of-scope id gets the same 404 as an unknown one.
router.param('id', agentScopeParam);

interface AgentEntry {
  id: string;
  tier: string;
  /** Who this seat reports to, for the hierarchy view (quest-orchestra, Shaw's Quest).
   *  OPTIONAL on purpose: only ~20 of 35 live seats set it, and a standalone seat has no
   *  parent to invent. A consumer treats absent as "unknown", never as "reports to nobody
   *  in particular" — those are different claims. */
  reports_to?: string;
  name: string;
  machine: string;
  tmux_session: string;
  always_on: boolean;
  status: string;
  current_task: string | null;
  last_updated: string | null;
  tmux_alive: boolean;
  inbox_count: number;
  machine_status: string;
  /** How many generations this agent's lineage has, when the identity DB is readable. Absent
   *  (never 0) when there is no DB or no history, so a client just offers no history list. */
  generations_total?: number;
  [key: string]: unknown;
}

// Load plain English agent descriptions for client-facing views
function getAgentDescriptions(): Record<string, string> {
  const descFile = join(dataDir(), 'state', 'agent-descriptions.json');
  try { return JSON.parse(readFileSync(descFile, 'utf-8')); } catch { return {}; }
}

router.get('/', async (_req: Request, res: Response) => {
  try {
    const cached = peekAgentsList(_req);
    if (cached) { res.json(cached); return; }
    const snapshotAt = detectorSnapshotAt();
    const registry = getRegistry() as Record<string, unknown> | null;
    const agentDefs = (registry?.agents ?? {}) as Record<string, Record<string, unknown>>;
    // DB-first under cutover (DEC-1788554471): registry.json flaps on foreign-branch
    // checkouts of the shared tree, dropping brand-new agents -> phantom
    // `unregistered:<name>` chips. Union the DB canonical live head over the flat
    // agentDefs (DB-wins per root; NEVER drops a flat key), so a registered live
    // agent is in the registered set (no unregistered mint) and carries the CURRENT
    // live-head tmux_session. Fail-safe: if the DB is absent/unreadable the flat
    // registry is used unchanged. INERT: the DB is touched only when armed.
    // DEC-1790826247484632: the same canonical read also answers "is this row a parked
    // rotation leftover". Kept null outside cutover / on an unreadable DB, which means the
    // leftover rule does not fire at all rather than degrade to name-plus-status.
    let canonIndex: CanonicalIndex | null = null;
    if (isCutoverActive()) {
      try {
        const canon = getCanonicalAgents();
        canonIndex = buildCanonicalIndex(canon);
        if (canon) {
          for (const [root, c] of Object.entries(canon)) {
            const existing = agentDefs[root] || {};
            agentDefs[root] = {
              name: root,
              tier: c.tier ?? undefined,
              reports_to: (c as { reports_to?: string }).reports_to ?? undefined,
              machine: c.machine ?? undefined,
              runtime: c.runtime ?? undefined,
              cwd: c.cwd ?? undefined,
              always_on: true,
              lineage_root: root,
              ...existing,            // keep registry's richer fields when present
              tmux_session: c.tmux_session,   // DB wins on the live-head identity
              generation: c.generation ?? (existing as any).generation,
            } as Record<string, unknown>;
          }
        }
      } catch { /* fail-safe: flat registry unchanged */ }
    }
    const states = getAllAgentStates();
    const inboxCounts = getInboxCounts();

    // Fast path: get local VPS tmux sessions (instant, no SSH)
    const localSessions = await getTmuxSessionNamesAsync();

    // Start unified status in background (may include Mac SSH probe)
    // Don't await — use cached data for immediate response
    const unifiedStatusPromise = getUnifiedAgentStatus(registry);
    // Give it 200ms to complete, otherwise use local-only data
    let unifiedStatus: Record<string, any> = {};
    try {
      unifiedStatus = await Promise.race([
        unifiedStatusPromise,
        new Promise<Record<string, any>>((resolve) => setTimeout(() => resolve({}), 200))
      ]);
    } catch { /* use empty */ }

    const agents: AgentEntry[] = [];
    // Sessions of the rows left out below, so a leftover never comes back as an unregistered chip.
    const hiddenSessions = new Set<string>();
    for (const [id, def] of Object.entries(agentDefs)) {
      const state = states[id] || {};
      const tmuxSession = (def.tmux_session as string) || id;
      const unified = unifiedStatus[id];
      // If unified status not ready, check local tmux directly for VPS agents
      // Liveness-pre-union fix (gm msg_7d936165): observed local liveness beats
      // the machine label — a DB-union seat with NULL machine must not read
      // alive:false while its tmux session is live here (agents-identity.ts).
      const { machine, alive: isLocalAlive } =
        resolveMachineAndLiveness(def.machine as string | undefined, tmuxSession, localSessions as Set<string>);
      const agent: AgentEntry = {
        id,
        ...hierarchyFieldsFor(def),
        name: (def.name as string) || id,
        machine,
        tmux_session: tmuxSession,
        always_on: (def.always_on as boolean) || false,
        status: (state.status as string) || 'unknown',
        current_task: (state.current_task as string) || null,
        last_updated: (state.last_updated as string) || null,
        tmux_alive: unified?.tmux_alive ?? isLocalAlive,
        alive: unified?.tmux_alive ?? isLocalAlive,
        inbox_count: inboxCounts[id] || 0,
        machine_status: unified?.machine_status ?? (isThisHost(machine) ? 'online' : 'unknown'),
        // Spread remaining def and state fields
        ...def,
        ...state,
      };
      // R3 precedence law: identity fields flow DOWN from DB/registry only —
      // the state-file spread above must not clobber them (blank-name spawn
      // stubs blanked seats off the web dashboard; see agents-identity.ts).
      applyIdentityPrecedence(agent, def, id, tmuxSession, machine, unified?.tmux_alive ?? isLocalAlive);
      // One row per seat: leave out parked rotation leftovers and retired past generations. Here, AFTER
      // applyIdentityPrecedence, because both rules need the row's resolved liveness (a fresh local tmux probe sees
      // only this host's sessions) and must never hide a row that is alive. Before the detector pass, which can only
      // turn a row offline, so it cannot make a live row hideable. `def.status`, not `agent.status`: the state
      // spread and the detector pass both overwrite the latter.
      if (hiddenFromListing({ id, def: def as Record<string, unknown>, defs: agentDefs, alive: agent.alive as boolean, index: canonIndex })) {
        hiddenSessions.add(tmuxSession);
        continue;
      }
      // Defense-in-depth: the /agents UI iterates several fields with
      // (field||[]).forEach / .includes / .map — that guards null but NOT a
      // wrong TYPE. A registry record with a string where an array is expected
      // (e.g. tags:"a,b,c" or memory_scope:"global") white-screens the WHOLE
      // page. Coerce every array-expected field at the API boundary so one
      // malformed record can never crash the client. (Comma-string → split;
      // any other non-array/non-string → []).
      for (const f of ['tags', 'memory_scope', 'channels', 'blockers', 'files_touched', 'can_spawn', 'capabilities', 'skills']) {
        const v = (agent as any)[f];
        if (v === undefined) continue;
        if (typeof v === 'string') {
          (agent as any)[f] = v.split(',').map((s: string) => s.trim()).filter(Boolean);
        } else if (!Array.isArray(v)) {
          (agent as any)[f] = [];
        }
      }
      agents.push(agent);
    }

    // Discover unregistered tmux sessions (VPS local + Mac via cached probe)
    const registeredSessions = new Set([...agents.map(a => a.tmux_session), ...hiddenSessions]);
    const allTmuxSessions = localSessions;
    const unregistered: AgentEntry[] = [];

    // Registry-scoped by default (gm ruling msg_9f04c5f0): tmux is host-global.
    const showUnregistered = loadConfig().showUnregisteredSessions;
    unregistered.push(...discoverUnregistered(allTmuxSessions as Set<string>, registeredSessions, showUnregistered));

    // Discover unregistered sessions from ALL machines via heartbeats (same gate)
    if (showUnregistered) try {
      const { getMachineSessionsFromHeartbeat, getMachineStatus: getHBMachineStatus } = await import('./machines.js');
      const machinesToScan = ['mac', 'kai-studio', 'kai-macbook'];
      for (const machineId of machinesToScan) {
        const sessions = getMachineSessionsFromHeartbeat(machineId);
        const machineStatus = getHBMachineStatus(machineId);
        for (const session of sessions) {
          if (!registeredSessions.has(session) && !session.startsWith('session-')) {
            if (allTmuxSessions.has(session)) continue; // skip if on VPS
            unregistered.push({
              id: `${machineId}:${session}`,
              tier: 'T2',
              name: session,
              machine: machineId,
              tmux_session: session,
              always_on: false,
              status: 'running',
              current_task: null,
              last_updated: null,
              tmux_alive: true,
              alive: true,
              inbox_count: 0,
              machine_status: machineStatus === 'no_heartbeat' ? 'unknown' : machineStatus,
              unregistered: true,
            });
          }
        }
      }
    } catch {
      // Fallback: use old Mac cache probe if heartbeat module unavailable
      try {
        const macSessions = getMacSessionsCache();
        const macState = getMacStatus();
        for (const session of macSessions) {
          if (!registeredSessions.has(session) && !session.startsWith('session-')) {
            if (allTmuxSessions.has(session)) continue;
            unregistered.push({
              id: `mac:${session}`,
              tier: 'T2',
              name: session,
              machine: 'mac',
              tmux_session: session,
              always_on: false,
              status: 'running',
              current_task: null,
              last_updated: null,
              tmux_alive: true,
              alive: true,
              inbox_count: 0,
              machine_status: macState.status,
              unregistered: true,
            });
          }
        }
      } catch {}
    }

    // Non-tmux Claude instances — skip on VPS (slow lsof, minimal value)
    const nonTmuxInstances: { tty: string; pid: string; cwd: string }[] = [];

    // Combine all
    const allAgentsRaw = [...agents, ...unregistered];

    // Boundary de-dup (gm ruling msg_3c64434e, 2026-09-02): a retired/archived
    // predecessor row can carry the SAME id as its live successor (its stored def
    // spreads its own `id` field over the constructed one, e.g. the
    // rotation-autonomy-builder-gen2 archive row emitting id=rotation-autonomy-builder),
    // and a same-id dead row clobbers chips on last-writer-wins clients — including
    // the FROZEN iOS/watch surface which cannot be patched client-side. Contract:
    // exactly ONE row per id. Deterministic preference: alive first; then
    // non-retired status; then highest generation; then most recent
    // last_active/last_updated. Ties keep the incumbent. Never hides a live row
    // (a live row always outranks a dead one on the first key).
    const DEDUP_RETIRED = new Set(['offline', 'retired', 'dead', 'archived', 'stopped']);
    const dedupScore = (r: AgentEntry): [number, number, number, number] => [
      r.alive === true ? 1 : 0,
      DEDUP_RETIRED.has(String((r as any).status || '').toLowerCase()) ? 0 : 1,
      typeof (r as any).generation === 'number' ? (r as any).generation : -1,
      Math.max(
        Date.parse(String((r as any).last_active || '')) || 0,
        Date.parse(String((r as any).last_updated || '')) || 0,
      ),
    ];
    const dedupById = new Map<string, AgentEntry>();
    for (const row of allAgentsRaw) {
      const cur = dedupById.get(row.id);
      if (!cur) { dedupById.set(row.id, row); continue; }
      const a = dedupScore(cur), b = dedupScore(row);
      for (let i = 0; i < a.length; i++) {
        if (b[i] > a[i]) { dedupById.set(row.id, row); break; }
        if (b[i] < a[i]) break; // incumbent wins; full tie also keeps incumbent
      }
    }
    const allAgents = [...dedupById.values()];

    // Unify on the canonical v2 detector (VPS sessions). Served from a 15s
    // stale-while-revalidate cache — never blocks the request on the ~9s scan.
    try {
      const detector = await getDetectorStates(0);
      // Cold start (no scan yet): apply NOTHING — legacy fields stand, and the
      // no-session reclassification below must not fire off an empty snapshot.
      if (detector.size > 0) {
        for (const agent of allAgents) {
          // The machine label is a label, not evidence (liveness-pre-union rule): a session
          // that is live on THIS host gets the detector's verdict whatever its row says —
          // on a single-machine install rows may carry machine=mac (B1 finding 4 follow-up).
          if (!isThisHost(agent.machine) && !localSessions.has(agent.tmux_session)) continue;
          const d = detector.get(agent.tmux_session);
          if (d) { mergeDetector(agent, d); continue; }
          if (agent.unregistered) continue;
          const selfStatus = String(agent.status || '');
          agent.self_reported_status = selfStatus;
          agent.status_source = 'detector';
          if (!localSessions.has(agent.tmux_session)) {
            // Registered agent with NO tmux session — same rule as the iOS
            // gateway (one truth RULE, not just one truth source).
            const cls = classifyNoSession(!!agent.always_on, selfStatus);
            agent.status = cls.status;
            agent.activity = cls.activity;
            agent.tmux_alive = false;
            agent.alive = false;
          } else {
            // Session exists but holds no claude process (service pane or
            // shell) — same semantics as the detector/gateway: stopped.
            // Say what IS true: the session is up (so never Spawn a second one; open it). Never await
            // tmux here: a sequential 3s timeout per unmatched session blocked GET /api/agents (and the
            // event loop), so the pane's command comes from a cache refreshed in the background.
            agent.status = 'stopped';
            const note = paneNotes.note(agent.tmux_session);
            agent.pane_command = note.pane_command;
            agent.activity = note.activity;
          }
        }
      }
    } catch { /* detector unavailable -> legacy fields stand */ }
    for (const agent of allAgents) {
      if (!agent.context_pct) applyContextPct(agent, '');
    }

    // The live step (services/live-step.ts), for the cards' line: a headless seat from its supervisor log, a tmux seat
    // from its open chat stream's step when one is open (its transcript: the call's own description), else the pane
    // probe's verdict merged above.
    try {
      const headless = headlessSeats();
      for (const agent of allAgents) {
        const st = headless.has(agent.id)
          ? (headlessInDev(agent.id) ? null : headlessStep(agent.id, dataDir()))
          : streamStep(agent.id) !== undefined ? streamStep(agent.id) ?? null
          : (agent.status_source === 'detector' || agent.status_source === 'transcript')
            ? stepFromProbe({ state: agent.status, tool: agent.tool as string | undefined, state_age_s: agent.state_age_s as number | undefined }, null)
            : null;
        if (st) (agent as any).step = { agent_id: agent.id, ...st };
      }
    } catch { /* no step: the cards show the state as before */ }

    allAgents.sort((a, b) => a.tier.localeCompare(b.tier) || a.name.localeCompare(b.name));

    const online = allAgents.filter((a) => a.tmux_alive).length;

    // Add plain English descriptions for client-facing views
    const descriptions = getAgentDescriptions();
    for (const agent of allAgents) {
      const baseId = baseAgentId(agent.id);
      if (descriptions[baseId]) {
        agent.client_description = descriptions[baseId];
      }
    }

    // Server-side agent filtering by user permissions. Scope comes from the principal,
    // not raw headers: untrusted mode yields '*' (today's behaviour, unchanged), trusted
    // mode yields [] when the proxy asserted no scope — fail closed, not wide open.
    // The rule lives in lib/agent-scope.ts and is shared with every /:id route, so the list and
    // the per-agent routes cannot drift apart: before 2026-10-02 this was the ONLY place it was
    // applied, and the 16 /:id routes beside it had no check at all.
    const _p = principal(_req);
    const visibleAgents = allAgents.filter((a) => canPrincipalSeeAgent(_p, a));

    // How many generations each agent's lineage has, so the card can offer its history. One
    // GROUP BY per poll; absent DB => no counts, and the card simply offers no history.
    const genCounts = getGenerationCounts();
    if (genCounts) {
      for (const a of visibleAgents) {
        // Keyed on the canonical ROOT: `generations.root` never carries a discovery prefix,
        // and applyIdentityPrecedence has already pinned `a.id` to the agentDefs key, so
        // baseAgentId is the only remaining gap between the two.
        const n = genCounts[baseAgentId(a.id)];
        if (n) a.generations_total = n;
      }
    }

    // The one status chip every surface draws, computed by the gateway (lib/gatewayChips.ts),
    // then lifted to needs_you when the shared store says this seat still needs the operator.
    const chips = gatewayChips.current();
    const approvals = countPendingApprovalsByAgent();
    const inbox = countInboxByAgent();
    const questions = peekPendingQuestionsByAgent();
    for (const a of visibleAgents) {
      const ids = [baseAgentId(a.id), a.id, (a as any).tmux_session].filter((x): x is string => !!x);
      const stored = ids.map((id) => getNeedsYou(id)).find((c) => !!c);
      // Approvals / inbox / questions come from the same cached sources the poller writes into
      // the store, so /api/agents stays accurate even when no SSE client is driving the poller.
      // Menus stay on the last computed store value (or the current flag if the store is cold).
      const menus = stored?.menus ?? (a.has_pending_menu ? 1 : 0);
      const needs = buildNeedsYou({
        approvals: lookupCount(approvals, ...ids),
        menus,
        questions: lookupCount(questions, ...ids),
        inbox: lookupCount(inbox, ...ids) || a.inbox_count || 0,
        other: detectorNeedsYou(a.status) && menus === 0 ? 1 : 0,
      });
      (a as any).needs_you = needs;
      if (needs.menus > 0) a.has_pending_menu = true;
      const c = chips.get(baseAgentId(a.id)) || chips.get(a.id);
      if (needsYouActionable(needs) && c && c.kind !== 'external') {
        (a as any).chip = { ...c, status: 'needs_you' };
      } else if (c) {
        (a as any).chip = c;
      }
    }

    // Each agent's project (projects.json, inherited up reports_to), its name and full name ("Demo · dev"), and when
    // it last sent or got a message, for the sidebar's project groups and their order (lib/agentIdentity.ts).
    try {
      decorateIdentity(visibleAgents as any, {
        knowledge: getProjectsKnowledge(), names: readSeatNames(dataDir()),
        lastMessage: await lastMessages(), registry: agentDefs as any,
      });
    } catch (e) { console.error(`[agents] identity decoration skipped: ${e}`); }

    // Each seat's newest conversation line for the list's second row (services/last-preview.ts): read from a warm map,
    // then brought up to date in the background for the next list and the status stream.
    for (const a of visibleAgents) (a as any).last_preview = previews.get(a.id);
    void previews.refresh(visibleAgents.map((a) => a.id));

    const visibleOnline = visibleAgents.filter((a) => a.tmux_alive).length;

    const body = {
      agents: visibleAgents,
      total: visibleAgents.length,
      online: visibleOnline,
      unregistered_tmux: unregistered.length,
      non_tmux_claude: nonTmuxInstances,
      non_tmux_count: nonTmuxInstances.length,
      detector_age_ms: detectorCacheAgeMs(),
    };
    rememberAgentsList(_req, body, snapshotAt);
    res.json(body);
  } catch (err) {
    res.status(500).json({ error: 'Failed to load agents', detail: String(err) });
  }
});

// Past generations of one agent, newest first, for the history list on its card. `:id` means
// router.param('id') applies the same per-agent scope check as every other /:id route.
router.get('/:id/generations', (req: Request, res: Response) => {
  const rows = getGenerations(req.params.id as string);
  res.json({ generations: rows ?? [] });
});

// GET/PUT /api/agents/pins — the faces pinned at the top of the sidebar's agent list, saved per person on the
// server (lib/agentPins.ts), so they follow you across devices the way saved looks do.
router.get('/pins', (req: Request, res: Response) => {
  const who = principal(req)?.username;
  if (!who) { res.status(401).json({ ok: false, error: 'no identity' }); return; }
  res.json({ ok: true, pins: readPins(dataDir(), who) });
});
router.put('/pins', (req: Request, res: Response) => {
  const who = principal(req)?.username;
  if (!who) { res.status(401).json({ ok: false, error: 'no identity' }); return; }
  const pins = cleanPins(req.body?.pins);
  if (!pins) { res.status(400).json({ ok: false, error: 'pins must be a list of agent ids' }); return; }
  writePins(dataDir(), who, pins);
  res.json({ ok: true, pins });
});

// Helper: a read from the gateway (the avatar, voice and assistant-name stores live behind it); null on any failure,
// so one missing piece never fails the whole identity.
async function gatewayRead(pathAndQuery: string): Promise<any | null> {
  const token = readGatewayToken();
  if (!token) return null;
  try {
    const r = await fetch(`${GATEWAY_URL}${pathAndQuery}`, {
      headers: { 'Authorization': `Bearer ${token}` }, signal: AbortSignal.timeout(5000),
    });
    const body: any = await r.json().catch(() => null);
    return r.ok && body && body.ok !== false ? body : null;
  } catch { return null; }
}

// GET /api/agents/:id/identity — the one place an agent's identity is read: name, full name and old names (seat names;
// Arturo's is a seat name too), avatar look, voice (its own or the install's) and how this person sees it (prefs).
// Read-only; each store keeps its own write route and rules (rename, PUT /api/arturo/avatar, PUT /api/arturo/ptt/voice,
// PUT /api/agents/:id/prefs). History and telemetry stay keyed by the id, so a rename never splits them.
router.get('/:id/identity', async (req: Request, res: Response) => {
  const who = principal(req)?.username;
  if (!who) { res.status(401).json({ ok: false, error: 'no identity' }); return; }
  if (!isAgentId(req.params.id)) { res.status(400).json({ ok: false, error: 'bad agent id' }); return; }
  const root = baseAgentId(req.params.id);
  const registry = (getRegistry() as any)?.agents || {};
  const builtin = root === 'arturo';
  if (!builtin && !registry[root] && !registry[req.params.id]) { res.status(404).json({ ok: false, error: 'Agent not found' }); return; }
  const names = readSeatNames(dataDir());
  const [avatar, voice, assistant] = await Promise.all([
    gatewayRead(`/arturo/avatar?agent=${encodeURIComponent(root)}`),
    gatewayRead(`/arturo/ptt/voice?agent=${encodeURIComponent(root)}`),
    builtin ? gatewayRead('/arturo/assistant/name') : Promise.resolve(null),
  ]);
  let name: string; let fullName: string; let project: any = null;
  if (builtin) {
    name = assistant?.name || names.get(root)?.name || 'Arturo';
    fullName = name;
  } else {
    const [row] = decorateIdentity([{ id: root, ...(registry[root] || registry[req.params.id]) }],
      { knowledge: getProjectsKnowledge() as any, names, lastMessage: new Map(), registry });
    name = row.display_name || root; fullName = row.full_name || name; project = row.project ?? null;
  }
  const pick = (o: any, keys: string[]) => (o ? Object.fromEntries(keys.filter((k) => k in o).map((k) => [k, o[k]])) : null);
  res.json({
    ok: true, id: root, builtin, name, full_name: fullName, project, aliases: names.get(root)?.aliases || [],
    avatar: pick(avatar, ['shape', 'color', 'eyeColor', 'eyeStyle', 'chosen']),
    voice: pick(voice, ['vendor', 'voice_id', 'title', 'scope']),
    prefs: readPrefs(dataDir(), who, root),
  });
});

// GET/PUT /api/agents/:id/prefs {style?, accent?} — how this person sees this agent (lib/agentPrefs.ts): chat style
// (modern | bubbles | dev) and an accent colour, saved per person on the server. `null` clears a field back to the
// default. Any agent id, Arturo's included: the view is the person's own choice.
router.get('/:id/prefs', (req: Request, res: Response) => {
  const who = principal(req)?.username;
  if (!who) { res.status(401).json({ ok: false, error: 'no identity' }); return; }
  if (!isAgentId(req.params.id)) { res.status(400).json({ ok: false, error: 'bad agent id' }); return; }
  res.json({ ok: true, agent: req.params.id, ...readPrefs(dataDir(), who, req.params.id) });
});
router.put('/:id/prefs', (req: Request, res: Response) => {
  const who = principal(req)?.username;
  if (!who) { res.status(401).json({ ok: false, error: 'no identity' }); return; }
  if (!isAgentId(req.params.id)) { res.status(400).json({ ok: false, error: 'bad agent id' }); return; }
  const r = cleanPrefsChange(req.body);
  if ('error' in r) { res.status(400).json({ ok: false, error: r.error }); return; }
  writePrefs(dataDir(), who, req.params.id, r.change);
  res.json({ ok: true, agent: req.params.id, ...readPrefs(dataDir(), who, req.params.id) });
});

// GET/PUT /api/agents/:id/settings {auto_compact?, show_compaction?, compact_at?} — the seat's rotation settings
// (lib/seatSettings.ts, the twin of scripts/seat_settings.py). Per AGENT, unlike /prefs: every person sees and changes
// the same values; each change is recorded in the seat's history with who made it. The supervisor reads them at every
// turn end, so a change applies on the next turn.
// `rotates`: whether this seat can use our rotation at all (lib/seatSettings.ts seatRotates); the slideout hides the
// rotation rows when it can't, and a change for such a seat is refused (409).
router.get('/:id/settings', async (req: Request, res: Response) => {
  if (!isAgentId(req.params.id)) { res.status(400).json({ ok: false, error: 'bad agent id' }); return; }
  // `compact_now`: whether a person's "/compact" can run for this seat (lib/seatSettings.ts seatCanCompactNow, the
  // gateway's gate, contract/compact-gate.json): the slideout offers "Compact now" only where it can work. A seat in
  // Dev is not headless to the gateway, so it is not offered there either.
  res.json({ ok: true, agent: req.params.id, rotates: seatRotates(req.params.id, getRegistry() as any),
             compact_now: seatCanCompactNow(req.params.id, getRegistry() as any, headlessSeats(), headlessInDev),
             agent_calls: await agentCallsLabel(req.params.id),
             takes_calls: agentCallSwitch(dataDir(), req.params.id) === true,
             in_dev: headlessInDev(req.params.id),
             ...readSeatSettings(dataDir(), req.params.id), history: seatHistory(dataDir(), req.params.id).slice(-20) });
});
/** `agent_calls`: whether a call to this agent is its own call (lib/agentCallGate.ts, the voice side's
 *  agent_call.enabled() on the relay engine, contract/agent-call-gate.json); a seat in Dev counts, and `in_dev` beside
 *  it lets the call bar offer Back to chat. Headless as the voice side resolves it (headless_switch.headless_seat): the id's
 *  own switch entry, else a switched-on seat whose registry row has the id as its tmux session. */
async function agentCallsLabel(id: string): Promise<boolean> {
  const agents = ((getRegistry() as any)?.agents || {}) as Record<string, any>;
  const headless = headlessSeats();
  const seat = headless.has(id) ? id
    : Object.entries(agents).find(([s, row]) => headless.has(s) && row && row.tmux_session === id)?.[0] ?? null;
  const facts = {
    // The switch by the id the call names, as agent_call.enabled reads it.
    switch_on: agentCallSwitch(dataDir(), id),
    headless: seat !== null,
    registry_runtime: seat && typeof agents[seat]?.runtime === 'string' ? agents[seat].runtime : null,
    engine: 'unreachable' as const,
  };
  // Only a seat that passes everything else asks for the engine (a network read, cached).
  if (!agentCallGoesToSeat({ ...facts, engine: 'relay' })) return false;
  return agentCallGoesToSeat({ ...facts, engine: await liveEngine() });
}

router.put('/:id/settings', (req: Request, res: Response) => {
  const who = principal(req)?.username;
  if (!who) { res.status(401).json({ ok: false, error: 'no identity' }); return; }
  if (!isAgentId(req.params.id)) { res.status(400).json({ ok: false, error: 'bad agent id' }); return; }
  if (!seatRotates(req.params.id, getRegistry() as any)) { res.status(409).json({ ok: false, error: "This agent can't compact yet" }); return; }
  const r = cleanSettingsChange(req.body);
  if ('error' in r) { res.status(400).json({ ok: false, error: r.error }); return; }
  const now = writeSeatSettings(dataDir(), req.params.id, r.change, who);
  res.json({ ok: true, agent: req.params.id, rotates: true, ...now, history: seatHistory(dataDir(), req.params.id).slice(-20) });
});

// PUT /api/agents/:id/takes-calls {on} — the agent panel's "Takes calls" (Settings phase 1): whether a call to this agent
// is with the agent itself (state/agent-calls.json seats.<id>.on, the voice side's switch; other options kept). It
// affects everyone who calls the agent, so only an admin may change it.
router.put('/:id/takes-calls', (req: Request, res: Response) => {
  if (!isAgentId(req.params.id)) { res.status(400).json({ ok: false, error: 'bad agent id' }); return; }
  const known = (getRegistry() as { agents?: Record<string, unknown> } | null)?.agents ?? {};
  if (!Object.prototype.hasOwnProperty.call(known, req.params.id)) { res.status(404).json({ ok: false, error: `Agent '${req.params.id}' not found` }); return; }
  if (installRole(req) !== 'admin') { res.status(403).json({ ok: false, error: 'Only an admin can change this' }); return; }
  const on = (req.body || {}).on;
  if (typeof on !== 'boolean') { res.status(400).json({ ok: false, error: 'on: true or false' }); return; }
  writeAgentCallSwitch(dataDir(), req.params.id, on);
  recordSettingChange(dataDir(), { key: `agent.takesCalls.${req.params.id}`, scope: 'everyone', by: changedBy(req), at: new Date().toISOString(), value: on });
  res.json({ ok: true, agent: req.params.id, takes_calls: on });
});

// PUT /api/agents/:id/name {name} — rename an agent (scripts/identity_store/seat_names.py: names unique per project,
// old names kept as aliases forever, ids never change). Anyone on the account may rename; the refusal reason comes
// back as written ("'dev' is already the name of dev-demo ...").
router.put('/:id/name', (req: Request, res: Response) => {
  const id = req.params.id;
  const name = req.body?.name;
  if (!isSafeAgentId(id)) { res.status(400).json({ ok: false, error: 'bad agent id' }); return; }
  if (typeof name !== 'string' || !name.trim() || name.length > 60) { res.status(400).json({ ok: false, error: 'name required' }); return; }
  execFile('python3', ['-m', 'scripts.identity_store.seat_names', 'set', id, name, '--by', 'dashboard'],
    { timeout: 15000, cwd: CODE_ROOT, env: { ...process.env, ORCHESTRA_DIR: dataDir() } }, (err, stdout) => {
      let out: any = null;
      try { out = JSON.parse(String(stdout || '').trim().split('\n').pop() || 'null'); } catch { out = null; }
      if (out && typeof out === 'object') { res.status(out.ok ? 200 : 409).json(out); return; }
      res.status(500).json({ ok: false, error: err ? String(err.message || err).slice(0, 300) : 'no answer from rename' });
    });
});

router.get('/:id', async (req: Request, res: Response) => {
  try {
    const id = req.params.id as string;
    const registry = getRegistry() as Record<string, unknown> | null;
    const agentDefs = (registry?.agents ?? {}) as Record<string, Record<string, unknown>>;
    const def = agentDefs[id];
    if (!def) {
      res.status(404).json({ error: `Agent '${id}' not found` });
      return;
    }

    // ONE seat's state: every identity projection rewrites state/agents/*.json, so the full walk re-parses 2,000+
    // files right after a spawn, when the spawn's own probe asks for this seat (gm msg_94c04146).
    const state = getAgentState(id);
    const inboxCounts = getInboxCounts();
    const tmuxSession = (def.tmux_session as string) || id;
    const localSessions = await getTmuxSessionNamesAsync();

    const agent = {
      id,
      ...def,
      ...state,
      tmux_alive: localSessions.has(tmuxSession),
      inbox_count: inboxCounts[id] || 0,
    } as unknown as AgentEntry;

    // Same canonical detector truth as the fleet list (cached; non-blocking).
    try {
      if (isThisHost(def.machine as string | undefined) || localSessions.has(tmuxSession)) {
        const detector = await getDetectorStates();
        mergeDetector(agent, detector.get(tmuxSession));
      }
    } catch { /* legacy fields stand */ }

    res.json(agent);
  } catch (err) {
    res.status(500).json({ error: 'Failed to load agent', detail: String(err) });
  }
});

// POST /api/agents/:id/spawn
router.post('/:id/spawn', async (req: Request, res: Response) => {
  try {
    const registry = getRegistry();
    const task = req.body?.task;
    const result = await spawnAgent(req.params.id as string, registry, task);
    res.json(result);
  } catch (err) {
    res.status(500).json({ error: 'Spawn failed', detail: String(err) });
  }
});

// POST /api/agents/:id/revive  {mode?: 'auto' | 'resume' | 'fresh'}
// Bring a dead agent back (scripts/revive_agent.py): resume reopens its last session where it left off (only when
// that session still exists); fresh starts its next generation with a briefing on what it last did; auto (the
// default, the Resume button) resumes when it can, else starts fresh. Answers once Claude is running in its pane,
// a few seconds; the rest of the spawn finishes in the background. A retired agent has no registry row, so the id
// is checked for safety, not against the registry; the script decides whether it exists.
export function reviveArgv(id: unknown, mode: unknown): string[] | { error: string } {
  if (!isSafeAgentId(id)) return { error: 'bad agent id' };
  const m = mode === undefined || mode === null || mode === '' ? 'auto' : mode;
  if (m !== 'auto' && m !== 'resume' && m !== 'fresh') return { error: 'mode must be auto, resume or fresh' };
  return [join(CODE_ROOT, 'scripts', 'revive_agent.py'), id, '--mode', m];
}

router.post('/:id/revive', (req: Request, res: Response) => {
  const argv = reviveArgv(req.params.id, req.body?.mode);
  if (!Array.isArray(argv)) { res.status(400).json({ ok: false, error: argv.error }); return; }
  execFile('python3', argv, { timeout: 30000, cwd: CODE_ROOT, env: { ...process.env, ORCHESTRA_DIR: dataDir() } },
    (err, stdout) => {
      let out: any = null;
      try { out = JSON.parse(String(stdout || '').trim().split('\n').pop() || 'null'); } catch { out = null; }
      if (out && typeof out === 'object') { res.status(out.ok ? 200 : 409).json(out); return; }
      res.status(500).json({ ok: false, error: err ? String(err.message || err).slice(0, 300) : 'no answer from revive' });
    });
});

// POST /api/agents/:id/wake
// Wake a seat the memory ceiling PARKED (its session closed, state/parked/<root>.json left behind): the dashboard
// calls this when a chat is opened, so it is cheap when there is nothing to do. No parked file -> 200
// {ok:true, action:'not-parked'} with no process started. Otherwise one call to the resume helper (the same one the
// message router uses for mail), which reopens the saved conversation and deletes the parked file: 200
// {ok:true, action:'resumed'|'already-up', ms} once the seat is up, 502 {ok:false, action:'failed'} when it is not.
export function parkedRoot(id: unknown, parkedDir: string): string | null {
  if (!isSafeAgentId(id)) return null;
  for (const c of [id as string, (id as string).replace(/-g\d+$/, '')]) {
    if (existsSync(join(parkedDir, `${c}.json`))) return c;
  }
  return null;
}

export function wakeArgv(root: string): string[] {
  const helper = process.env.ORCHESTRA_RESUME_HELPER || join(dataDir(), 'scripts', 'memory_ceiling.py');
  return [helper, 'resume', root, '--why', 'dashboard'];
}

router.post('/:id/wake', (req: Request, res: Response) => {
  if (!isSafeAgentId(req.params.id)) { res.status(400).json({ ok: false, error: 'bad agent id' }); return; }
  const root = parkedRoot(req.params.id, join(dataDir(), 'state', 'parked'));
  if (!root) { res.json({ ok: true, action: 'not-parked' }); return; }
  execFile('python3', wakeArgv(root), { timeout: 150000, env: { ...process.env, ORCHESTRA_DIR: dataDir() } },
    (err, stdout) => {
      let out: any = null;
      try { out = JSON.parse(String(stdout || '').trim().split('\n').pop() || 'null'); } catch { out = null; }
      if (!err && out && typeof out === 'object') { res.json({ ok: true, ...out }); return; }
      // The chat shows `error` to the person: the helper's own words (it says `reason`), else plain words. execFile's
      // message ("Command failed: python3 /path/... resume ...") goes to the server log only.
      if (err) console.warn(`[wake] ${root}: ${String(err.message || err).slice(0, 300)}`);
      const words = (out && typeof out === 'object' && (out.error || out.reason))
        || (err && (err as any).killed ? 'the seat did not come up in time'
          : out && typeof out === 'object' ? 'the seat did not come back up' : 'no answer from the resume helper');
      res.status(502).json({ ok: false, root, action: 'failed', error: String(words).slice(0, 300) });
    });
});

// POST /api/agents/:id/kill
router.post('/:id/kill', async (req: Request, res: Response) => {
  try {
    const registry = getRegistry();
    const result = await killAgent(req.params.id as string, registry);
    res.json(result);
  } catch (err) {
    res.status(500).json({ error: 'Kill failed', detail: String(err) });
  }
});

/**
 * POST /api/agents/:id/message — GONE (410) since 2026-09-30.
 *
 * This wrote a JSON file into `queue/inbox/<agent>/` and answered `{sent:true}`. Nothing
 * reads that directory — prompts/infrastructure.md says so outright ("DO NOT use
 * queue/inbox/ — they are deprecated") — so every message sent through it was silently
 * discarded while the UI reported success. Found by test during the 2D QA pass and
 * reproduced twice, once through the UI and once by curl straight at this route. The
 * operator could believe an instruction had reached an agent and have it vanish.
 *
 * It answers 410 rather than being deleted outright, deliberately. A deleted route 404s,
 * which reads as a typo or a stale client; 410 with a pointer tells any surviving caller
 * exactly what happened and what to use instead. The one thing this path must never do
 * again is succeed.
 *
 * Durable replacement: POST /api/agents/:id/send (api/src/routes/agent-send.ts), which goes
 * through msg_store. Client: sendToAgent() in dashboard/src/lib/agentSend.ts.
 */
export function handleDeprecatedMessage(req: Request, res: Response): void {
  console.warn('[gone] POST /api/agents/:id/message — a caller is still using the dropped send path', {
    agentId: req.params.id,
    hasBody: Boolean(req.body?.message),
  });
  res.status(410).json({
    error: 'This endpoint is gone: it wrote to queue/inbox/, which no agent reads.',
    code: 'endpoint_gone',
    use_instead: 'POST /api/agents/:id/send',
  });
}
router.post('/:id/message', handleDeprecatedMessage);

// GET /api/agents/:id/output — capture last N lines from agent's tmux pane
router.get('/:id/output', (req: Request, res: Response) => {
  const registry = getRegistry() as any;
  const agent = registry?.agents?.[String(req.params.id)];

  // Support both registered and unregistered agents
  let session: string;
  if (agent) {
    session = (agent.tmux_session as string) || String(req.params.id);
  } else if (String(req.params.id).startsWith('unregistered:')) {
    session = String(req.params.id).replace('unregistered:', '');
  } else {
    session = String(req.params.id);
  }
  // DB-first click target under cutover (DEC-1788554471): if the id is a canonical
  // root, attach to the CURRENT live head from the DB — never a stale registry
  // tmux_session that would exit/miss the pane. Fail-safe: keep `session` on any miss.
  if (isCutoverActive()) {
    try {
      const live = canonicalTmuxSession(String(req.params.id));
      if (live) session = live;
    } catch { /* fail-safe: keep the flat-resolved session */ }
  }

  const lines = parseInt(req.query.lines as string) || 50;
  const machine = agent?.machine || 'vps';

  try {
    let output: string;
    if (machine === 'mac') {
      // Mac agent — SSH to Mac
      output = execFileSync('ssh', [
        '-o', 'ConnectTimeout=3', '-o', 'StrictHostKeyChecking=no',
        '-o', 'IdentitiesOnly=yes', '-i', `${process.env.HOME}/.ssh/id_ed25519`,
        macSshTarget(),
        `/opt/homebrew/bin/tmux capture-pane -t ${session} -p -S -${lines}`,
      ], { encoding: 'utf-8', timeout: 8000 });
    } else {
      // VPS agent — local tmux (no SSH needed)
      output = execFileSync('tmux', ['capture-pane', '-t', session, '-p', '-S', `-${lines}`], {
        encoding: 'utf-8', timeout: 5000
      });
    }
    res.json({ agent_id: req.params.id, session, lines: output.trim().split('\n'), raw: output.trim() });
  } catch (err: any) {
    res.json({ agent_id: req.params.id, session, lines: [], raw: '', error: 'Session not found or not attached' });
  }
});

// Helper: capture tmux pane content
function captureTmux(session: string, machine: string, lines: number = 50): string {
  try {
    if (machine === 'mac') {
      return execFileSync('ssh', [
        '-o', 'ConnectTimeout=3', '-o', 'StrictHostKeyChecking=no',
        '-o', 'IdentitiesOnly=yes', '-i', `${process.env.HOME}/.ssh/id_ed25519`,
        macSshTarget(),
        `/opt/homebrew/bin/tmux capture-pane -t ${session} -p -S -${lines}`,
      ], { encoding: 'utf-8', timeout: 8000 }).trim();
    }
    return execFileSync('tmux', ['capture-pane', '-t', session, '-p', '-S', `-${lines}`], {
      encoding: 'utf-8', timeout: 5000
    }).trim();
  } catch { return ''; }
}

// Helper: verified injection via the watch gateway (the ONE 3-gated transport:
// idle-state gate, active-turn guard, composer-occupied guard w/ ghost
// discrimination + force override). Web and iOS now share this path — raw
// send-keys remains ONLY for Mac agents the local gateway can't reach.
// #85 reader: WATCH_GATEWAY_TOKEN_FILE (what `orchestra init` exports) first, the legacy
// ~/.config/jarvis path only as a fallback. A fresh install has no ~/.config/jarvis at all.
const GATEWAY_URL = gatewayUrl();  // #84 class: env, then [gateway] in orchestra.toml

async function gatewayInject(session: string, text: string, force: boolean, hold = false):
    Promise<GatewayInjectReply> {
  const token = readGatewayToken();
  if (!token) throw new Error('gateway token unavailable');
  const resp = await fetch(`${GATEWAY_URL}/agent-message`, {
    method: 'POST',
    headers: { 'Authorization': `Bearer ${token}`, 'Content-Type': 'application/json',
      // A person typed this (the dashboard terminal): the gateway counts it as the operator's.
      'X-Actor': 'operator:web' },
    // hold: the dashboard asked for held answers (accepts:['held']); the gateway then keeps what it cannot type now.
    body: JSON.stringify({ session, text, force, ...(hold ? { accepts: ['held'] } : {}) }),
    signal: AbortSignal.timeout(25000),
  });
  const body: any = await resp.json().catch(() => ({}));
  return {
    delivered: !!body.delivered,
    held: !!body.held,
    hold_failed: resp.status === 503 && !!body.hold_failed,
    message_id: typeof body.message_id === 'string' ? body.message_id : undefined,
    busy: !!body.busy,
    reason: body.reason,
    state: body.state,
    activity: body.activity,
  };
}

// Helper: answer a pending decision menu via the gateway's two-phase /agent-key
// (spec 2026-08-10-interleaving-and-decision-options §2). Same 3-gated transport
// family as gatewayInject — the gateway re-checks the LIVE detector for a
// pending_menu (the menu IS the proof a digit is safe), so a menu that vanished
// between web render and tap returns 409 (answered elsewhere). Digits 1-9 only;
// confirm:false -> 428 needs_confirm; confirm:true -> sends the digit (no Enter).
// Returns the gateway status verbatim so the OptionsCard can drive its UX.
// `expect` is the menu the web card rendered ({question, context}): the gateway answers only if
// that menu is still the one on screen (a tap meant for prompt A never answers prompt B).
export interface MenuExpect { question: string; context?: string | null }

// Far above what the detector captures (120 lines of a pane); the gateway uses the same bound.
const EXPECT_MAX = 64 * 1024;

export function menuExpectOf(raw: unknown): MenuExpect | null | 'bad' {
  if (raw === undefined || raw === null) return null;
  if (typeof raw !== 'object') return 'bad';
  const { question, context } = raw as Record<string, unknown>;
  if (typeof question !== 'string' || question.length > EXPECT_MAX) return 'bad';
  if (context !== undefined && context !== null && (typeof context !== 'string' || context.length > EXPECT_MAX)) return 'bad';
  return { question, context: (context as string | null | undefined) ?? '' };
}

/** The gateway's bound on a typed answer (watch_gateway ANSWER_TEXT_MAX). */
const WRITE_IN_MAX = 2000;

/** Own words on a live menu ({write_in: {n, text}}, Shaw 11-30): the write-in option's number and the words, exactly as
 *  typed, or 'bad'. They ride their own field, never `key` + `text`: an API without this answers 400 "key required" and
 *  sends nothing, where a dropped `text` would have pressed the write-in digit alone and stranded an open text field. */
export function writeInOf(raw: unknown): { n: string; text: string } | null | 'bad' {
  if (raw === undefined || raw === null) return null;
  if (typeof raw !== 'object') return 'bad';
  const { n, text } = raw as Record<string, unknown>;
  const num = typeof n === 'number' && Number.isInteger(n) ? String(n) : n;
  if (typeof num !== 'string' || !/^[1-9]$/.test(num)) return 'bad';
  // Blank as the gateway reads it (Python's strip also drops U+0085 and U+001C-U+001F, which JS trim keeps): words it
  // would strip to nothing would send the write-in digit alone (review r64 MAJOR).
  if (typeof text !== 'string' || !text.replace(/[\s\x1c-\x1f\x85]/g, '') || text.length > WRITE_IN_MAX) return 'bad';
  // A NUL or a lone surrogate fails the gateway's typing AFTER it pressed the write-in digit (an open field left behind).
  if (text.includes('\0') || /[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]/.test(text)) return 'bad';
  return { n: num, text };
}

/** A pick's note ({key, note}): one line typed into the option's own notes field on a Claude preview menu (the gateway
 *  replays it with the card's note path, fail-closed). The gateway's own rule (note_is_one_line): some words, no control
 *  character, no line or paragraph separator; plus no NUL or lone surrogate, which tmux cannot type. null = none. */
export function noteOf(raw: unknown): string | null | 'bad' {
  if (raw === undefined || raw === null) return null;
  if (typeof raw !== 'string' || !raw.trim() || raw.length > WRITE_IN_MAX) return 'bad';
  if (/[\x00-\x1f\x7f-\x9f\u2028\u2029]/.test(raw)) return 'bad';
  if (/[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]/.test(raw)) return 'bad';
  return raw;
}

/** Who answers a menu from the dashboard, as the gateway records it (by + surface web): this API holds the fleet bearer,
 *  which names no person, so the request says who (X-Actor operator:web:<user>, as deliver-now does). A name that is
 *  not printable ASCII is left out whole: fetch refuses a header value above U+00FF (a name must never cost the answer),
 *  and a name with letters cut out would read like evidence of someone else. */
export function menuAnswerActor(who?: string | null): string {
  const raw = (who || '').trim();
  const name = /^[\x20-\x7e]*$/.test(raw) ? raw.slice(0, 48).trim() : '';
  return `operator:web${name ? ':' + name : ''}`;
}

/** Whether a gateway answer reply means the menu was answered on screen: 200, not ok:false, not a dry run, and not
 *  a 200 that says it did not land (delivered:false: the replay stopped with the menu still up, or a retry of an
 *  answer already on record), unless the menu had already left the screen (delivery menu_gone). */
export function menuWasAnswered(r: { status: number; body: any }): boolean {
  if (r.status !== 200 || r.body?.ok === false || r.body?.armed === false) return false;
  return r.body?.delivered !== false || r.body?.delivery === 'menu_gone';
}

async function gatewayKey(session: string, key: string, confirm: boolean, expect: MenuExpect | null, actor: string,
                          answer?: 'dismiss', text?: string, note?: string): Promise<{ status: number; body: any }> {
  const token = readGatewayToken();
  if (!token) throw new Error('gateway token unavailable');
  const resp = await fetch(`${GATEWAY_URL}/agent-key`, {
    method: 'POST',
    headers: { 'Authorization': `Bearer ${token}`, 'Content-Type': 'application/json', 'X-Actor': actor },
    body: JSON.stringify({ session, key, confirm, ...(expect ? { expect } : {}), ...(answer ? { answer } : {}), ...(text ? { text } : {}),
      ...(note ? { note } : {}) }),
    // a note is replayed step by step (arrows, n, the words, Enter, each verified): longer than a digit, and under the
    // dashboard proxy's 30 s idle timeout so the person sees this answer, not a proxy error
    signal: AbortSignal.timeout(note ? 25000 : 10000),
  });
  const body: any = await resp.json().catch(() => ({}));
  return { status: resp.status, body };
}

// Helper: the gateway's /agent-model (scripts/agent_model.py has the rules). GET lists the models this
// agent can switch to; PUT switches it: live where the CLI allows, else at its next rotation, and a busy
// agent's switch waits for its turn to end. A person picked it, so the request says so (X-Actor).
async function gatewayModel(session: string, model?: string, effort?: string): Promise<{ status: number; body: any }> {
  const token = readGatewayToken();
  if (!token) throw new Error('gateway token unavailable');
  const put = model !== undefined;
  const resp = await fetch(put ? `${GATEWAY_URL}/agent-model` : `${GATEWAY_URL}/agent-model?session=${encodeURIComponent(session)}`, {
    method: put ? 'PUT' : 'GET',
    headers: { 'Authorization': `Bearer ${token}`, 'Content-Type': 'application/json', 'X-Actor': 'operator:web' },
    ...(put ? { body: JSON.stringify({ session, model, ...(effort ? { effort } : {}) }) } : {}),
    // A live switch waits for the CLI to confirm it ("Set model to …", then "Set effort level to …"); under the
    // dashboard proxy's own wait for this route, so the picker hears an answer rather than a dropped connection.
    signal: AbortSignal.timeout(put ? MODEL_PUT_TIMEOUT_MS : 10000),
  });
  const body: any = await resp.json().catch(() => ({}));
  return { status: resp.status, body };
}

// Helper: send keys to tmux session (LEGACY — Mac agents only; VPS goes
// through gatewayInject above)
function sendToTmux(session: string, machine: string, text: string) {
  if (machine === 'mac') {
    const escaped = text.replace(/'/g, "'\\''");
    execFileSync('ssh', [
      '-o', 'ConnectTimeout=3', '-o', 'StrictHostKeyChecking=no',
      '-o', 'IdentitiesOnly=yes', '-i', `${process.env.HOME}/.ssh/id_ed25519`,
      macSshTarget(),
      `/opt/homebrew/bin/tmux send-keys -t ${session} '${escaped}' Enter`,
    ], { timeout: 8000 });
  } else {
    execFileSync('tmux', ['send-keys', '-t', session, text, 'Enter'], { timeout: 5000 });
  }
}

// POST /api/agents/:id/inject — send text into running tmux session, poll for output
// Mail waiting for this agent, and "Deliver now" (lib/deliverNow.ts, scripts/deliver_now.py).
router.get('/:id/held', async (req: Request, res: Response) => {
  const session = sessionFor(getRegistry(), String(req.params.id));
  if (!session) { res.status(404).json({ error: 'Agent not found' }); return; }
  try {
    const { status, body } = await held(defaultDeliverNowDeps(), session);
    res.status(status).json(body);
  } catch (err: any) {
    res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err?.message });
  }
});

router.post('/:id/deliver-now', async (req: Request, res: Response) => {
  const session = sessionFor(getRegistry(), String(req.params.id));
  if (!session) { res.status(404).json({ error: 'Agent not found' }); return; }
  // A chip that knows its send only by client name (still being typed: no id yet): the same press as /send-now's
  // (routes/agent-send.ts handleSendNowByClientId), which picks send-now or deliver-now from what the send became.
  const nb = req.body || {};
  if ((nb.message_id === undefined || nb.message_id === null || nb.message_id === '') && nb.client_send_id !== undefined) {
    try { await handleSendNowByClientId(defaultAgentSendNowDeps, defaultSendLedgerDeps, req, res); }
    catch (err) {
      console.error('[agents] deliver-now by client_send_id failed:', (err as any)?.message || err);
      res.status(500).json({ ok: false, error: 'internal error' });
    }
    return;
  }
  try {
    const who = principal(req)?.username;
    // A chip's press names its message (gm msg_23eb0458); absent = the session-wide press.
    const messageId = (req.body || {}).message_id;
    const { status, body } = await deliverNow(defaultDeliverNowDeps(), session, who ? String(who).slice(0, 48) : undefined,
      messageId === undefined || messageId === null ? undefined : messageId);
    res.status(status).json(body);
  } catch (err: any) {
    res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err?.message });
  }
});

router.post('/:id/inject', async (req: Request, res: Response) => {
  const { text } = req.body;
  if (!text) { res.status(400).json({ error: 'text required' }); return; }

  const registry = getRegistry() as any;
  const agent = registry?.agents?.[String(req.params.id)];

  let session: string;
  if (agent) {
    session = (agent.tmux_session as string) || String(req.params.id);
  } else if (String(req.params.id).startsWith('unregistered:')) {
    session = String(req.params.id).replace('unregistered:', '');
  } else {
    res.status(404).json({ error: 'Agent not found' }); return;
  }

  const machine = agent?.machine || 'vps';
  const isLongText = text.length > 120 || text.includes('\n');

  try {
    // Capture "before" snapshot
    const beforeOutput = captureTmux(session, machine, 30);

    if (machine !== 'mac') {
      // VPS: the ONE verified transport (same as iOS). It gates on agent
      // state, never pastes over typed input, and verifies the submit —
      // the raw-send "extra Enter" hack is obsolete on this path.
      const r = await gatewayInject(session, text, !!req.body.force, wantsHeld(req.body));
      if (!r.delivered) {
        // Held (a 200 that says so), or the old 409 busy / 502 refusal: lib/injectReply.ts.
        const reply = injectRefusalReply(r);
        res.status(reply.status).json(reply.body);
        return;
      }
    } else {
      // Mac agents: legacy raw path (local gateway can't reach Mac tmux).
      sendToTmux(session, machine, text);
      if (isLongText) {
        await new Promise(r => setTimeout(r, 500));
        try {
          execFileSync('ssh', [
            '-o', 'ConnectTimeout=3', '-o', 'StrictHostKeyChecking=no',
            '-o', 'IdentitiesOnly=yes', '-i', `${process.env.HOME}/.ssh/id_ed25519`,
            macSshTarget(),
            `/opt/homebrew/bin/tmux send-keys -t ${session} Enter`,
          ], { timeout: 8000 });
        } catch {}
      }
    }

    // Poll for new output (up to 8 seconds, every 500ms)
    let newOutput = '';
    for (let i = 0; i < 16; i++) {
      await new Promise(r => setTimeout(r, 500));
      const currentOutput = captureTmux(session, machine, 30);
      if (currentOutput && currentOutput !== beforeOutput) {
        newOutput = currentOutput;
        // Check if agent is still processing (look for spinner/working indicators)
        const lastLine = currentOutput.split('\n').filter(l => l.trim()).pop() || '';
        const isStillWorking = /[⏳⏵✻●◐◑◒◓⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]/.test(lastLine) ||
          /\b(working|thinking|processing|reading|writing|running)\b/i.test(lastLine);
        if (!isStillWorking) break;
      }
    }

    // Log activity
    const activityFile = join(process.env.ORCHESTRA_DIR!, 'activity.jsonl');
    const event = JSON.stringify({
      timestamp: new Date().toISOString(),
      agent: req.params.id,
      event: 'message_injected',
      detail: text.slice(0, 100)
    });
    try { appendFileSync(activityFile, event + '\n'); } catch {}

    // LEARNING: Log dashboard inject interaction
    const user = actingAgent(req) || loadConfig().operatorId;
    logInteraction({
      channel: 'dashboard',
      userId: user,
      input: text.slice(0, 500),
      tool: 'inject_message',
      toolArgs: { agent_id: req.params.id, session },
      toolResult: 'success',
      response: newOutput ? newOutput.slice(0, 500) : '',
      latencyMs: Date.now() - Date.now(), // TODO: track actual timing
    });

    res.json({
      injected: true,
      agent_id: req.params.id,
      session,
      output: newOutput ? newOutput.split('\n') : [],
      raw_output: newOutput,
    });
  } catch (err: any) {
    // LEARNING: Log failure
    const user = actingAgent(req) || loadConfig().operatorId;
    logInteraction({
      channel: 'dashboard',
      userId: user,
      input: (req.body?.text || '').slice(0, 500),
      tool: 'inject_message',
      toolArgs: { agent_id: req.params.id },
      toolResult: 'error',
      error: err.message,
    });
    res.status(500).json({ error: 'Failed to inject', detail: err.message });
  }
});

// POST /api/agents/:id/key — send special keys (Escape, Enter, numbers, Ctrl-C, etc.)
/** A headless seat's Stop: its pane holds the seat's supervisor, not the TUI, so Esc into the pane would stop
 *  nothing. True for Escape on a switched-on headless seat that is not in Dev (in Dev the pane IS its TUI). */
export function stopGoesToInterrupt(agentId: string, key: string,
  headless: Set<string> = headlessSeats(), inDev: (id: string) => boolean = headlessInDev): boolean {
  return /^(esc|escape)$/i.test(key.trim()) && headless.has(agentId) && !inDev(agentId);
}

router.post('/:id/key', async (req: Request, res: Response) => {
  const { key } = req.body;
  if (!key) { res.status(400).json({ error: 'key required' }); return; }
  if (stopGoesToInterrupt(String(req.params.id), String(key))) {
    // The CLI's own interrupt, through the gateway (which checks the seat is mid-turn).
    const session = modelSession(req, res);
    if (!session) return;
    try {
      const r = await gatewayPost('/agent-interrupt', { session }, 15000);
      res.status(r.status).json({ ...r.body, key, session, agent_id: req.params.id, sent: !!r.body?.ok });
    } catch (err: any) {
      res.status(502).json({ error: 'gateway unreachable', detail: err.message });
    }
    return;
  }
  // Any other key on a headless seat outside Dev would land in its supervisor's pane (Ctrl-C there stops the
  // supervisor). In Dev the pane is the CLI's TUI and the keys are the terminal view's own: they go through.
  if (paneHoldsSupervisor(String(req.params.id))) {
    res.status(409).json({ error: 'headless', detail: PANE_IS_SUPERVISOR, key, agent_id: req.params.id });
    return;
  }

  const registry = getRegistry() as any;
  const agent = registry?.agents?.[String(req.params.id)];
  let session: string;
  if (agent) {
    session = (agent.tmux_session as string) || String(req.params.id);
  } else if (String(req.params.id).startsWith('unregistered:')) {
    session = String(req.params.id).replace('unregistered:', '');
  } else {
    res.status(404).json({ error: 'Agent not found' }); return;
  }

  // Key policy lives in lib/special-keys.ts (ctrl-z refused: RED ALERT)
  const resolved = resolveSpecialKey(String(key));
  if (!resolved.ok) { res.status(400).json({ error: resolved.reason, key }); return; }
  const tmuxKeys = resolved.tmux;
  const machine = agent?.machine || 'vps';

  try {
    for (const k of tmuxKeys) {
      if (machine === 'mac') {
        execFileSync('ssh', [
          '-o', 'ConnectTimeout=3', '-o', 'StrictHostKeyChecking=no',
          '-o', 'IdentitiesOnly=yes', '-i', `${process.env.HOME}/.ssh/id_ed25519`,
          macSshTarget(),
          `/opt/homebrew/bin/tmux send-keys -t ${session} ${k}`,
        ], { timeout: 8000 });
      } else {
        execFileSync('tmux', ['send-keys', '-t', session, k], { timeout: 5000 });
      }
    }
    res.json({ sent: true, key, session, machine, agent_id: req.params.id });
  } catch (err: any) {
    res.status(500).json({ error: 'Failed to send key', detail: err.message, machine });
  }
});

// POST /api/agents/:id/inject-raw — send text WITHOUT auto-Enter (for interactive prompts)
router.post('/:id/inject-raw', (req: Request, res: Response) => {
  const { text } = req.body;
  if (!text) { res.status(400).json({ error: 'text required' }); return; }

  const registry = getRegistry() as any;
  const agent = registry?.agents?.[String(req.params.id)];
  let session: string;
  if (agent) {
    session = (agent.tmux_session as string) || String(req.params.id);
  } else if (String(req.params.id).startsWith('unregistered:')) {
    session = String(req.params.id).replace('unregistered:', '');
  } else {
    res.status(404).json({ error: 'Agent not found' }); return;
  }

  // Typing into a prompt is pane control, so it stays a keystroke; on a headless seat outside Dev it would type into
  // the supervisor's pane, so it is refused there (text for the agent itself goes through /send).
  if (paneHoldsSupervisor(String(req.params.id))) {
    res.status(409).json({ error: 'headless', detail: PANE_IS_SUPERVISOR, agent_id: req.params.id });
    return;
  }
  try {
    // Send text without Enter — for typing into prompts
    execFileSync('tmux', ['send-keys', '-t', session, text], { timeout: 5000 });
    res.json({ injected: true, agent_id: req.params.id, session, noEnter: true });
  } catch (err: any) {
    res.status(500).json({ error: 'Failed to inject', detail: err.message });
  }
});

// POST /api/agents/:id/agent-key — answer a pending decision menu (OptionsCard).
// Proxies the gateway's two-phase /agent-key; passes the status through so the
// web card mirrors iOS (428 needs_confirm, 409 menu gone, 403 key not enabled).
router.post('/:id/agent-key', async (req: Request, res: Response) => {
  const { key, confirm } = req.body || {};
  // answer:"dismiss" refuses the menu (the gateway presses Escape on the checked menu); it carries no key.
  const dismiss = (req.body || {}).answer === 'dismiss';
  // Own words: the write-in option and the words, typed into the live menu at once (the gateway's three-phase).
  const writeIn = writeInOf((req.body || {}).write_in);
  if (writeIn === 'bad') { res.status(400).json({ error: 'write_in must be {n: 1-9, text: non-blank, <= 2000 chars}' }); return; }
  if (writeIn && (key || dismiss)) { res.status(400).json({ error: 'key and write_in are exclusive' }); return; }
  if (!key && !dismiss && !writeIn) { res.status(400).json({ error: 'key required' }); return; }
  const note = noteOf((req.body || {}).note);
  if (note === 'bad') { res.status(400).json({ error: 'note must be one line of text, <= 2000 chars' }); return; }
  if (note && (writeIn || dismiss)) { res.status(400).json({ error: 'a note goes with a key, not with write_in or dismiss' }); return; }
  const expect = menuExpectOf((req.body || {}).expect);
  if (expect === 'bad') { res.status(400).json({ error: 'expect must be {question, context?} strings' }); return; }

  const registry = getRegistry() as any;
  const agent = registry?.agents?.[String(req.params.id)];
  let session: string;
  let machine = 'vps';
  if (agent) {
    session = (agent.tmux_session as string) || String(req.params.id);
    machine = (agent.machine as string) || 'vps';
  } else if (String(req.params.id).startsWith('unregistered:')) {
    session = String(req.params.id).replace('unregistered:', '');
  } else {
    res.status(404).json({ error: 'Agent not found' }); return;
  }

  // Menus are answered through the VPS gateway only (it holds the detector +
  // policy). Mac agents have no gateway seam for keys yet.
  if (!isThisHost(machine)) {
    res.status(400).json({ error: 'agent-key only supported for agents on this host' });
    return;
  }

  try {
    // The Tailscale login when there is one (a tailnet member is not the configured operator), else the principal;
    // no name at all is no name (never changedBy's 'unknown').
    const actor = menuAnswerActor(tailscaleLogin(req) ?? principal(req)?.username);
    const r = writeIn ? await gatewayKey(session, writeIn.n, !!confirm, expect, actor, undefined, writeIn.text)
      : await gatewayKey(session, dismiss ? '' : String(key), !!confirm, expect, actor, dismiss ? 'dismiss' : undefined,
        undefined, note ?? undefined);
    // The gateway took the answer: the menu leaves the feed now, not after the gateway's next sweep. A dry run (a
    // respond with armed:false) typed nothing, so its menu stays.
    if (menuWasAnswered(r)) noteMenuAnswered(session);
    res.status(r.status).json(r.body);
  } catch (err: any) {
    res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err.message });
  }
});

/** How long /menu-submit waits for the gateway (dashboard-proxy.js waits a little longer: MENU_SUBMIT_PROXY_TIMEOUT_MS). */
export const MENU_SUBMIT_PROXY_TIMEOUT_MS = 60000;

// Helper: a POST to the gateway as the operator (the dashboard); its status comes back as is.
async function gatewayPost(path: string, body: Record<string, unknown>, timeoutMs: number): Promise<{ status: number; body: any }> {
  const token = readGatewayToken();
  if (!token) throw new Error('gateway token unavailable');
  const resp = await fetch(`${GATEWAY_URL}${path}`, {
    method: 'POST',
    headers: { 'Authorization': `Bearer ${token}`, 'Content-Type': 'application/json', 'X-Actor': 'operator:web' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(timeoutMs),
  });
  return { status: resp.status, body: await resp.json().catch(() => ({})) };
}

// POST /api/agents/:id/menu-capture — every question of a multi-part menu on the agent's screen (the gateway's
// /agent-menu-capture: it pages with Right only, never Enter or a digit, and presses nothing unless a menu is on screen
// and the operator is on its first part). POST /api/agents/:id/menu-submit {answers:[{part, ns, text?}], card_id,
// confirm} — answer it, bound to the card it was drawn from (the gateway's /menu-submit: 428 until confirmed).
router.post('/:id/menu-capture', async (req: Request, res: Response) => {
  const session = modelSession(req, res);
  if (!session) return;
  try {
    const r = await gatewayPost('/agent-menu-capture', { session }, 25000);
    res.status(r.status).json(r.body);
  } catch (err: any) {
    res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err.message });
  }
});

router.post('/:id/menu-submit', async (req: Request, res: Response) => {
  const { answers, card_id, confirm } = req.body || {};
  if (!Array.isArray(answers) || !answers.length) { res.status(400).json({ ok: false, error: 'answers required' }); return; }
  if (typeof card_id !== 'string' || !card_id) { res.status(400).json({ ok: false, error: 'card_id required' }); return; }
  const session = modelSession(req, res);
  if (!session) return;
  try {
    // 60 s, this route only (gm msg_933f3226): the gateway replays a multi-part answer key by key with a read-back
    // per tick (PR #794); a 4-part menu with own words on every part can pass 25 s while the gateway is still
    // working, and a proxy timeout then shows the person a false error.
    const r = await gatewayPost('/menu-submit', { session, answers, card_id, confirm: confirm === true },
      MENU_SUBMIT_PROXY_TIMEOUT_MS);
    if (menuWasAnswered(r)) noteMenuAnswered(session);
    res.status(r.status).json(r.body);
  } catch (err: any) {
    res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err.message });
  }
});

// POST /api/agents/:id/dev {on, force?} — a headless seat's Dev round trip (the gateway's /agent-dev): on=true stops
// its headless process and resumes it as the TUI in its pane (same session, same environment); on=false, Back to
// chat, ends the TUI and starts the headless process again (409 while the TUI is busy, unless force). 404 for a
// seat that is not headless: Dev for a tmux seat is the terminal as it is.
/** The Dev request's body as the gateway takes it, or 'bad'. Only a real boolean switches; force is opt-in. */
export function devRequestOf(body: unknown): { on: boolean; force: boolean } | 'bad' {
  const b = (body && typeof body === 'object' ? body : {}) as { on?: unknown; force?: unknown };
  if (typeof b.on !== 'boolean') return 'bad';
  return { on: b.on, force: b.force === true };
}

/** Whether this seat runs headless, and whether its TUI holds the pane right now (Dev). A tmux seat is
 *  {headless:false}: its Dev is the terminal as it always was. */
export function devInfoOf(agentId: string, headless: Set<string> = headlessSeats(),
  inDev: (id: string) => boolean = headlessInDev): { headless: boolean; dev: boolean } {
  const h = headless.has(agentId);
  return { headless: h, dev: h && inDev(agentId) };
}

router.get('/:id/dev', (req: Request, res: Response) => {
  res.json({ ok: true, ...devInfoOf(String(req.params.id)) });
});

router.post('/:id/dev', async (req: Request, res: Response) => {
  const ask = devRequestOf(req.body);
  if (ask === 'bad') { res.status(400).json({ ok: false, error: 'on (true|false) required' }); return; }
  const session = modelSession(req, res);
  if (!session) return;
  try {
    const r = await gatewayPost('/agent-dev', { session, ...ask }, 50000);
    res.status(r.status).json(r.body);
  } catch (err: any) {
    res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err.message });
  }
});

// GET /api/agents/:id/model — the model this agent runs and the ones it can switch to (each with a reason when
// it cannot). PUT {model, effort?} switches it. Both proxy the gateway's /agent-model and pass its status through, so the
// picker can say what happened: switched (200), waiting for the turn to end (202), not offered (422), busy (503).
function modelSession(req: Request, res: Response): string | null {
  const registry = getRegistry() as any;
  const agent = registry?.agents?.[String(req.params.id)];
  if (!agent) { res.status(404).json({ ok: false, error: 'Agent not found' }); return null; }
  // Like menus, a model is switched through this host's gateway only.
  if (!isThisHost((agent.machine as string) || 'vps')) {
    res.status(400).json({ ok: false, error: 'model switching is only supported for agents on this host' });
    return null;
  }
  return (agent.tmux_session as string) || String(req.params.id);
}

router.get('/:id/model', async (req: Request, res: Response) => {
  const session = modelSession(req, res);
  if (!session) return;
  try {
    const r = await gatewayModel(session);
    res.status(r.status).json(r.body);
  } catch (err: any) {
    res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err.message });
  }
});

router.put('/:id/model', async (req: Request, res: Response) => {
  // {model, effort?}: an effort level (lib/agentModelPut.ts) is applied too, Claude by /effort, Codex in its picker.
  const put = parseModelPut(req.body);
  if ('error' in put) { res.status(400).json({ ok: false, error: put.error }); return; }
  const session = modelSession(req, res);
  if (!session) return;
  try {
    const r = await gatewayModel(session, put.model, put.effort);
    res.status(r.status).json(r.body);
  } catch (err: any) {
    res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err.message });
  }
});

// GET /api/agents/:id/decisions — the approval cards this agent filed, pending AND answered, so its chat can
// show each one as a bubble under the message it belongs to, and keep it (answered) as part of the history.
// Read-only. Mirrors of the agent's own on-screen CLI menus (menu_bridge rows, op_key "menu:...") are left
// out: the pinned menu card owns those while they are up. Once one is answered or dismissed, the gateway's
// record of it (state/menu-answers.jsonl) comes back here as a one-line `menu_answer` entry, so the chat
// keeps what was asked and what was chosen. Cards (and menu lines) from before the agent's current
// generation began are left out: after a rotation or a fresh session the chat no longer holds the
// conversation they belonged to, so they live on the Approvals page instead of being pinned at the top
// of the successor's chat. `generation_started_at` says where that line is. Answering cards goes through the existing
// /api/approvals/unified/:id/{approve,deny,answer} routes, which stamp who answered and where.
export function decisionStatus(row: { status?: string | null; expires_at?: string | null; retired_at?: string | null;
                                      superseded_by?: string | null }, _now = Date.now()): string {
  const s = String(row.status || 'pending');
  if (row.superseded_by) return 'superseded';
  if (row.retired_at || s === 'retired') return 'withdrawn';
  // Discarded is the card's ✕ (web or iOS): the person closed it, the agent didn't.
  if (s === 'discarded') return 'dismissed';
  // A card stays open until someone answers it: expires_at is still stored, but the expiry sweep is off by
  // default (approval.py expire-sweep does nothing unless EXPIRE_PENDING=1), so a pending card past its
  // expires_at is still waiting, exactly as "Needs you", the bell and the Approvals page count it. Showing it
  // as expired would tell the person a question is gone that the agent is in fact still blocked on. Only a
  // card the sweep actually expired reads as expired.
  if (s === 'pending') return 'pending';
  if (s === 'expired') return 'expired';
  if (s === 'resumed' || s === 'answered' || s === 'approved' || s === 'denied' || s === 'rejected') return 'answered';
  return s;
}

/** The gateway's answered/dismissed menu records for one tmux session, as one-line decision entries. */
export function menuAnswerDecisions(lines: string[], session: string, agent: string, sinceMs: number): any[] {
  const out: any[] = [];
  lines.forEach((line, i) => {
    let r: any;
    try { r = JSON.parse(line); } catch { return; }
    if (!r || r.session !== session || typeof r.at !== 'string' || !(Date.parse(r.at) >= sinceMs)) return;
    out.push({
      id: `menu-answer-${Date.parse(r.at)}-${i}`, from_agent: agent, kind: 'menu_answer', state: 'answered',
      question: String(r.question || ''), summary: null, options: [],
      menu: r.option_n ? { options: [{ n: String(r.option_n), label: String(r.label || '') }] } : null,
      risk_level: null, reversibility: null, answer: r.dismissed ? 'dismiss' : 'answer',
      answer_text: r.text || null, option_n: r.option_n ? String(r.option_n) : null,
      // A web answer is the person at the dashboard (the line reads "Chose: …", not "<name> · Chose: …"); `by` on any
      // other record is an agent that answered for itself.
      answered_by: r.surface === 'web' ? null : (r.by || null), answer_surface: r.surface === 'web' ? 'web' : null,
      answer_device: null,
      created_at: r.at, answered_at: r.at, expires_at: null,
    });
  });
  return out.slice(-100);
}

/** Whether an ANSWERED card's answer has reached its agent: 'delivered' once the approval loop put it
 *  in the agent's pane (resumed_at), 'held' while it is recorded but still waiting to be delivered
 *  (the agent busy, or no live head yet), null for a card that is not answered. */
export function decisionDelivery(row: { status?: string | null; resumed_at?: string | null }): 'held' | 'delivered' | null {
  const s = String(row.status || '');
  if (row.resumed_at || s === 'resumed') return 'delivered';
  if (s === 'answered' || s === 'approved' || s === 'denied') return 'held';
  return null;
}

/** ", snoozed_until" when approval_requests has that column (it comes with the human_task columns, which an install
 *  arms separately), else "". queryDb answers a SELECT naming a missing column with no rows at all, which would
 *  empty the whole chat's cards, so the column is named only when it exists. Pure over the column names. */
export function snoozedUntilColumn(columns: Iterable<string>): string {
  return new Set(columns).has('snoozed_until') ? ', snoozed_until' : '';
}

/** The probe itself: snoozedUntilColumn over approval_requests' columns as they are now (an arm adds them at runtime,
 *  so this is read per request, not cached). A failed probe reads as no column, so the cards still show. Used by the
 *  chat's /decisions and by /approvals/unified/:id/card (a card opened from a reference). */
export function snoozedUntilSelect(query: (sql: string) => unknown[]): string {
  return snoozedUntilColumn((query(`SELECT name FROM pragma_table_info('approval_requests')`) as { name: string }[]).map((c) => c.name));
}

/** "friday_voice" when the owner reopened this card after Friday answered it by voice (evidence.voice_reopened, written
 *  by approval_schema.reopen_voice_answer; it stays after a later answer), else null. The raw evidence never leaves
 *  the server. Pure, for the decisions feed and its test. */
export function reopenedFromSurface(evidence: unknown): string | null {
  try {
    const ev = typeof evidence === 'string' && evidence ? JSON.parse(evidence) : null;
    const v = ev && typeof ev === 'object' ? (ev as any).voice_reopened : null;
    return v && typeof v === 'object' && typeof v.from_surface === 'string' ? v.from_surface : null;
  } catch {
    return null;
  }
}

router.get('/:id/decisions', async (req: Request, res: Response) => {
  // Loaded here, not at the top: lib/db opens tasks.db on import, and this router is imported by tests.
  const { queryDb } = await import('../lib/db.js');
  const { currentGenerationStart, beforeGeneration } = await import('../services/generation-start.js');
  const id = String(req.params.id);
  const registry = getRegistry() as any;
  const seat = registry?.agents?.[id] ? id : id.replace(/^unregistered:/, '');
  try {
    const snoozed = snoozedUntilSelect(queryDb);
    // evidence only when the column exists (a missing column empties the whole SELECT, as for snoozed_until)
    const evidenceCol = (queryDb(`SELECT name FROM pragma_table_info('approval_requests')`) as { name: string }[])
      .some((c) => c.name === 'evidence') ? ', evidence' : '';
    const rows = queryDb(
      `SELECT id, from_agent, kind, status, question, summary, options, menu, risk_level, reversibility, answer,
              answer_text, option_n, answered_by, answer_surface, answer_device, created_at, answered_at,
              expires_at, retired_at, superseded_by, resumed_at, resume_acked_at${evidenceCol}${snoozed}
         FROM approval_requests
        WHERE from_agent = ? AND (op_key IS NULL OR op_key NOT LIKE 'menu:%') AND COALESCE(origin, '') != 'menu_bridge'
          AND created_at >= ?
        ORDER BY created_at DESC LIMIT 100`,
      [seat, new Date(Date.now() - 60 * 86400_000).toISOString()]) as any[];
    const now = Date.now();
    const decisions = rows.reverse().map((r) => {
      let options: unknown = [];
      let menu: unknown = null;
      try { options = JSON.parse(r.options || '[]'); } catch { options = []; }
      try { menu = r.menu ? JSON.parse(r.menu) : null; } catch { menu = null; }
      menu = cleanSecretMenu(menu);
      const { evidence, ...row } = r;
      const reopened = reopenedFromSurface(evidence);
      // The card's one button {url, label} or null, checked here too: this feed reads the ledger directly. A Connect
      // card is gated as on the approvals feed (lib/connectCard.ts): never its raw spec, nothing to tap.
      const gated = connectRow({ kind: r.kind, options, menu, link: rowLink(r) }, clientConnects(req));
      options = gated.options;
      menu = gated.menu;
      return { ...row, options, menu, link: gated.link ?? null, ...rowJob(r), state: decisionStatus(r, now), delivery: decisionDelivery(r),
               ...(reopened ? { reopened_from_surface: reopened } : {}) };
    });
    let answered: any[] = [];
    try {
      const session = (registry?.agents?.[seat]?.tmux_session as string) || seat;
      const log = readFileSync(join(dataDir(), 'state', 'menu-answers.jsonl'), 'utf-8').split('\n').filter(Boolean);
      answered = menuAnswerDecisions(log, session, seat, now - 60 * 86400_000);
    } catch { /* no menu answered yet */ }
    let started: string | null = null;
    try { started = currentGenerationStart(seat); } catch { started = null; }
    const current = [...decisions, ...answered].filter((d) => !beforeGeneration(d.created_at, started));
    res.json({ agent: seat, generation_started_at: started, decisions: current });
  } catch (err: any) {
    res.status(500).json({ error: 'Failed to read decisions', detail: String(err?.message || err) });
  }
});

/** The gateway's durable records of multi-part answers (answer='batch') for one tmux session: the hydrated parts and
 *  the batch as submitted, skipped parts included. The chat draws an answered AskUserQuestion from these in
 *  preference to parsing the tool result's text. */
export function menuBatchRecords(rows: any[]): any[] {
  const out: any[] = [];
  for (const r of rows) {
    let menu: any = null;
    let answers: unknown = null;
    try { menu = r.menu ? JSON.parse(r.menu) : null; } catch { menu = null; }
    try { answers = JSON.parse(r.answer_text || 'null'); } catch { answers = null; }
    if (!menu || !Array.isArray(menu.parts) || !Array.isArray(answers)) continue;
    out.push({ id: r.id, answered_at: r.answered_at || null, parts: menu.parts, answers });
  }
  return out;
}

/** One approval_requests row, in any state, as the card a reference to it opens (a chip in a message): the
 *  decisions feed's shape (state, delivery, parsed options and menu), plus whether it mirrors an agent's terminal
 *  menu (op_key "menu:…", answered a pick OR words) and, for a recorded multi-part answer, that record. */
export function cardLookup(row: any, now = Date.now(), connects = false): any {
  let options: unknown = [];
  let menu: unknown = null;
  try { options = JSON.parse(row.options || '[]'); } catch { options = []; }
  try { menu = row.menu ? JSON.parse(row.menu) : null; } catch { menu = null; }
  const batch = row.answer === 'batch' ? menuBatchRecords([row])[0] ?? null : null;
  // The raw evidence never leaves the server: only the card's checked button {url, label} (or null) rides out.
  const { op_key: opKey, origin, evidence: _evidence, ...rest } = row;
  // op_key is the id the live pending_menu carries too (gateway /agent-screen), so a chip's card pairs with it by id.
  // A Connect card never carries its raw spec out (lib/connectCard.ts).
  return connectRow({
    ...rest, op_key: opKey ?? null, options, menu: cleanSecretMenu(menu), link: rowLink(row), ...rowJob(row),
    state: decisionStatus(row, now), delivery: decisionDelivery(row),
    terminal: /^menu:/.test(String(opKey || '')) || origin === 'menu_bridge', batch,
  }, connects);
}

router.get('/:id/menu-batches', async (req: Request, res: Response) => {
  const { queryDb } = await import('../lib/db.js');
  const id = String(req.params.id);
  const registry = getRegistry() as any;
  const seat = registry?.agents?.[id] ? id : id.replace(/^unregistered:/, '');
  const session = (registry?.agents?.[seat]?.tmux_session as string) || seat;
  const like = `menu:${session.replace(/[\\%_]/g, (c) => `\\${c}`)}:%`;
  try {
    const rows = queryDb(
      `SELECT id, menu, answer_text, answered_at FROM approval_requests
        WHERE kind = 'menu' AND answer = 'batch' AND op_key LIKE ? ESCAPE '\\' AND created_at >= ?
        ORDER BY answered_at DESC LIMIT 50`,
      [like, new Date(Date.now() - 60 * 86400_000).toISOString()]) as any[];
    res.json({ agent: seat, records: menuBatchRecords(rows) });
  } catch (err: any) {
    res.status(500).json({ error: 'Failed to read answer records', detail: String(err?.message || err) });
  }
});

// GET /api/agents/:id/prompt — read agent's system prompt file
router.get('/:id/prompt', (req: Request, res: Response) => {
  // Registered agents only, path contained (lib/agentPaths.ts): GET used to read ANY .md via ..%2F.
  const id = String(req.params.id);
  const agent = registeredAgent(getRegistry(), id);
  if (!agent) { res.status(404).json({ error: 'unknown agent' }); return; }
  let fullPath: string;
  try { fullPath = promptPathFor(PROMPT_ORCH(), id, agent); }
  catch { res.status(400).json({ error: 'bad prompt path' }); return; }
  const promptPath = agent.system_prompt || `prompts/${id}.md`;
  try {
    const content = readFileSync(fullPath, 'utf-8');
    res.json({ content, path: promptPath });
  } catch {
    res.json({ content: '', path: promptPath, error: 'File not found' });
  }
});

// PUT /api/agents/:id/prompt — update agent's system prompt file
router.put('/:id/prompt', (req: Request, res: Response) => {
  // gm msg_c146a84e: an UNREGISTERED id must NOT create a prompt file at all. That path, plus ..%2F
  // in the id, was an arbitrary .md write: fleet-wide prompt injection. Registered + contained only.
  const id = String(req.params.id);
  const agent = registeredAgent(getRegistry(), id);
  if (!agent) { res.status(404).json({ error: 'unknown agent' }); return; }
  // Block edits to T0 and always_on agents
  if (agent.tier === 'T0' || agent.always_on) {
    res.status(403).json({ error: 'This agent\'s prompt is protected' });
    return;
  }
  let fullPath: string;
  try { fullPath = promptPathFor(PROMPT_ORCH(), id, agent); }
  catch { res.status(400).json({ error: 'bad prompt path' }); return; }
  const promptPath = agent.system_prompt || `prompts/${id}.md`;
  try {
    const { content } = req.body;
    if (typeof content !== 'string') { res.status(400).json({ error: 'content required' }); return; }
    writeFileSync(fullPath, content, 'utf-8');
    res.json({ saved: true, path: promptPath });
  } catch (err: any) {
    res.status(500).json({ error: 'Failed to save', detail: err.message });
  }
});

// POST /api/agents/:id/task — structured task to inbox
router.post('/:id/task', (req: Request, res: Response) => {
  try {
    const { task, priority, context } = req.body;
    if (!task) { res.status(400).json({ error: 'task required' }); return; }
    const validPriorities = ['low', 'normal', 'high'];
    const prio = validPriorities.includes(priority) ? priority : 'normal';
    const agentId = req.params.id as string;
    // Registered agents only, inbox path contained (lib/agentPaths.ts): ..%2F used to mkdir + write anywhere.
    if (!registeredAgent(getRegistry(), agentId)) { res.status(404).json({ error: 'unknown agent' }); return; }
    const inboxDir = inboxDirFor(process.env.ORCHESTRA_DIR!, agentId);
    if (!existsSync(inboxDir)) mkdirSync(inboxDir, { recursive: true });
    const filename = `${Date.now()}_task_dashboard.json`;
    const msg = {
      id: `task_${Date.now()}`,
      type: 'task_request',
      from: 'operator-dashboard',
      to: agentId,
      subject: task.slice(0, 100),
      body: task,
      priority: prio,
      context: context || null,
      source: 'dashboard',
      created: new Date().toISOString()
    };
    writeFileSync(join(inboxDir, filename), JSON.stringify(msg, null, 2));
    res.json({ sent: true, file: filename, priority: prio });
  } catch (err) {
    res.status(500).json({ error: 'Task failed', detail: String(err) });
  }
});

// GET /api/agents/:id/messages — recent inbox/outbox messages
router.get('/:id/messages', (req: Request, res: Response) => {
  try {
    const agentId = req.params.id as string;
    const orchestraDir = process.env.ORCHESTRA_DIR!;
    const messages: Record<string, unknown>[] = [];
    // Reads every *.json under queue/inbox/<id>: a raw id listed and read any directory's JSON. Safe id
    // + containment, no registry check: a retired agent's inbox and outbox are legitimate history.
    if (!isSafeAgentId(agentId)) { res.status(400).json({ error: 'bad agent id' }); return; }

    // Read inbox messages
    const inboxDir = inboxDirFor(orchestraDir, agentId);
    if (existsSync(inboxDir)) {
      const inboxFiles = readdirSync(inboxDir).filter(f => f.endsWith('.json'));
      for (const file of inboxFiles) {
        try {
          const raw = readFileSync(join(inboxDir, file), 'utf-8');
          const parsed = JSON.parse(raw);
          parsed._source_dir = 'inbox';
          messages.push(parsed);
        } catch {}
      }
    }

    // Read outbox messages — scan last 3 days of date-based subdirectories
    const outboxDir = join(orchestraDir, 'queue', 'outbox');
    if (existsSync(outboxDir)) {
      const now = new Date();
      const dateDirs: string[] = [];
      for (let i = 0; i < 3; i++) {
        const d = new Date(now);
        d.setDate(d.getDate() - i);
        const dateStr = d.toISOString().slice(0, 10); // YYYY-MM-DD
        dateDirs.push(dateStr);
      }
      for (const dateDir of dateDirs) {
        const dirPath = join(outboxDir, dateDir);
        if (!existsSync(dirPath)) continue;
        const files = readdirSync(dirPath).filter(f => f.endsWith('.json'));
        for (const file of files) {
          try {
            const raw = readFileSync(join(dirPath, file), 'utf-8');
            const parsed = JSON.parse(raw);
            if (parsed.from === agentId || parsed.to === agentId) {
              parsed._source_dir = 'outbox';
              messages.push(parsed);
            }
          } catch {}
        }
      }
    }

    // Sort by created timestamp descending, return last 20
    messages.sort((a, b) => {
      const ta = (a.created as string) || '';
      const tb = (b.created as string) || '';
      return tb.localeCompare(ta);
    });

    const limited = messages.slice(0, 20);
    res.json({ messages: limited, total: messages.length });
  } catch (err) {
    res.status(500).json({ error: 'Failed to read messages', detail: String(err) });
  }
});

export default router;
