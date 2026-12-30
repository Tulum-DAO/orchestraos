/**
 * Arturo text bridge (tracks T2/T4) — the browser's path to Arturo's brain and its threads.
 *
 * POST /api/arturo/text        {text, conversation_id?, brain?, context?} -> gateway /arturo/text -> :5071/text
 * GET  /api/arturo/health                               -> gateway /arturo/health
 * GET  /api/arturo/threads     [?limit=&offset=]        -> gateway /arturo/threads      (G20)
 * GET  /api/arturo/threads/:id                          -> gateway /arturo/threads/{id} (G20; ?before=&limit= pages it)
 * PATCH /api/arturo/threads/:id {title}                -> gateway (rename a chat; '' puts the auto-title back)
 * DELETE /api/arturo/threads/:id [?forget_facts=1]      -> gateway (delete a chat and every copy of it; admin only;
 *                                                           the admin's login goes with it as ?by= for the log)
 * POST /api/arturo/threads/:id/cards/:cardId/dismiss    -> gateway (close a choice card, unanswered)
 * POST /api/arturo/transcribe  multipart {audio}       -> gateway /arturo/transcribe -> :5071/transcribe (item C)
 * GET  /api/arturo/ptt/vendor                           -> gateway /arturo/ptt/vendor  (which voice providers are set up)
 * GET  /api/arturo/ptt/voices  ?vendor=                 -> gateway /arturo/ptt/voices  (the server's voice rows)
 * GET  /api/arturo/ptt/voice   ?vendor=                 -> gateway /arturo/ptt/voice   (the voice the next call uses)
 * PUT  /api/arturo/ptt/voice   {vendor, voice_id, agent?} -> gateway /arturo/ptt/voice (the server validates it)
 * DELETE /api/arturo/ptt/voice ?vendor=&agent=           -> gateway /arturo/ptt/voice   (that agent back to the install's voice)
 * GET  /api/arturo/avatars                              -> gateway /arturo/avatars     (every saved avatar look)
 * GET  /api/arturo/avatar      ?agent=                  -> gateway /arturo/avatar      (one agent's look, or its default)
 * PUT  /api/arturo/avatar      {agent, shape?, color?, eyeColor?, eyeStyle?} -> gateway /arturo/avatar
 * DELETE /api/arturo/avatar    ?agent=                  -> gateway /arturo/avatar      (back to the default)
 * GET  /api/arturo/name                                 -> gateway /arturo/assistant/name (what the assistant is called)
 * PUT  /api/arturo/name        {name}                   -> gateway /arturo/assistant/name (the server validates it)
 * DELETE /api/arturo/name                               -> gateway /arturo/assistant/name (back to "Arturo")
 *
 * Same trust model as routes/voice.ts: this Node process is the only holder of the
 * gateway bearer; the browser never sees it and never reaches the gateway or :5071.
 * The token file and gateway URL come from `orchestra up`'s env (WATCH_GATEWAY_TOKEN_FILE /
 * WATCH_GATEWAY_URL); the legacy ~/.config/jarvis path is the fallback for a bare `node`.
 *
 * G20: the thread list is served from the SERVICE, not from the browser's localStorage, so
 * the home, the pill and the phone all read one thread space — and a thread outlives both a
 * browser reload and a service restart.
 */
import { Router } from 'express';
import { findImagePaths } from '../lib/imageRefs.js';
import { defaultImageRefsFor, windowFor, type RefsFor } from '../lib/mediaStore.js';
import { canPrincipalSeeAgent, defaultResolveTags } from '../lib/agent-scope.js';
import { gatewayUrl } from '../lib/gateway-url.js';
import { readFileSync } from 'fs';
import { loadConfig, dataDir } from '../lib/config.js';
import { tenantScope, installRole, changedBy, principal, type InstallRole } from '../lib/principal.js';

const GATEWAY_TOKEN_FILE = process.env.WATCH_GATEWAY_TOKEN_FILE
  || `${process.env.HOME}/.config/jarvis/watch-gateway-token`;
export const GATEWAY_URL = gatewayUrl();  // #84 class: env, then [gateway] in orchestra.toml

export function gatewayToken(): string {
  try { return readFileSync(GATEWAY_TOKEN_FILE, 'utf-8').trim(); } catch { return ''; }
}

export interface ArturoDeps {
  /** Images in the chat: the refs for the image paths one of Arturo's replies names (lib/mediaStore imageRefsFor,
   *  under his own roots). The API stamps them onto a thread's turns as it relays them, so the client never sends a path. */
  imageRefs?: RefsFor;
  /** Whether this caller may open an agent's media (GET /api/media/:id's own rule, lib/agent-scope canPrincipalSeeAgent).
   *  Arturo's refs are his; a viewer the media route would refuse gets none (a chip that can only 404 is worse than the
   *  path in the words). Injectable for tests; absent means that real check. */
  canSeeMedia?: (req: any, agentId: string) => boolean;
  /** Whether this install has opted into Arturo at all. Kept injectable so the
   * disabled state is tested without reading the host's real configuration. */
  enabled?: () => boolean;
  /** The gateway bearer. '' means "unavailable" — we never call the gateway without it. */
  token: () => string;
  /** One authed round trip; returns the upstream status so it can be passed through. */
  fetchJson: (url: string, init: RequestInit, timeoutMs: number) => Promise<{ status: number; body: any }>;
  /** Item C: stream a request body (multipart dictation clip) upstream untouched — fetchJson parses
   *  JSON and takes a materialised init, so the relay has its own seam. Returns status + parsed body. */
  pipeStream?: (url: string, headers: Record<string, string>, body: string, timeoutMs: number) =>
    Promise<{ status: number; contentType: string; body: unknown; json: () => Promise<any> }>;
  forwardStream: (url: string, req: any, headers: Record<string, string>, timeoutMs: number) => Promise<{ status: number; body: any }>;
  /** Whether the caller is an admin (the same role check /api/usage uses). Injectable so both
   *  answers are tested without identity headers; absent means that real check. */
  isAdmin?: (req: any) => boolean;
  /** The caller's role on the install (lib/principal installRole): the install's own voice is admin-only. Injectable for
   *  tests; absent means the real check. */
  installRole?: (req: any) => InstallRole;
  /** Who is asking, for a log (lib/principal changedBy). Injectable for tests. */
  actor?: (req: any) => string;
}

// Per-turn brain + page context (DEC-1790669162399904 §1.1-1.2). Shape checks only, for an early
// 400 with the proxy's own error names. The proxy is authoritative: it alone holds the model
// catalog, so a well-shaped but unlisted model is refused there. Only known fields are forwarded.
const MODEL_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}$/;
const CTX_FIELDS = ['route', 'entityKind', 'entityId', 'hint', 'widgetRoute'] as const;
const CTX_MAX = 300;
// Arturo used from inside another app (the finance tracker's Arturo button; dashboard/src/lib/arturoHost.ts): `app` names
// it, `page` is what its open page shows. Bounded here, and again by the proxy (services/arturo/host_page.py).
const APP_RE = /^[a-z0-9][a-z0-9-]{0,39}$/;
export const PAGE_TITLE_MAX = 120;
export const PAGE_SUMMARY_MAX = 1500;

type Refusal = { error: string; field: string };
type Picked<T> = { ok: true; value: T } | { ok: false; refusal: Refusal };

export function pickBrain(raw: unknown): Picked<{ provider: string; model: string }> {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return { ok: false, refusal: { error: 'bad_brain', field: 'brain' } };
  const { provider, model = '' } = raw as Record<string, unknown>;
  if (typeof provider !== 'string' || !provider || provider.length > 40) return { ok: false, refusal: { error: 'bad_brain', field: 'brain.provider' } };
  if (typeof model !== 'string' || (model !== '' && !MODEL_ID_RE.test(model))) return { ok: false, refusal: { error: 'unknown_model', field: 'brain.model' } };
  return { ok: true, value: { provider, model } };
}

export function pickContext(raw: unknown): Picked<Record<string, unknown>> {
  const bad: Picked<Record<string, unknown>> = { ok: false, refusal: { error: 'bad_context', field: 'context' } };
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return bad;
  const src = raw as Record<string, unknown>;
  if (typeof src.route !== 'string' || !src.route) return bad;
  const out: Record<string, unknown> = {};
  for (const k of CTX_FIELDS) {
    const v = src[k];
    if (v === undefined || v === null) continue;
    if (typeof v !== 'string' || v.length > CTX_MAX) return bad;
    out[k] = v;
  }
  if (src.cards !== undefined && src.cards !== null) {
    const cards = pickCards(src.cards);
    if (!cards) return { ok: false, refusal: { error: 'bad_context', field: 'context.cards' } };
    out.cards = cards;
  }
  if (src.app !== undefined && src.app !== null) {
    if (typeof src.app !== 'string' || !APP_RE.test(src.app)) return { ok: false, refusal: { error: 'bad_context', field: 'context.app' } };
    out.app = src.app;
  }
  if (src.page !== undefined && src.page !== null) {
    const page = pickPage(src.page);
    if (!page) return { ok: false, refusal: { error: 'bad_context', field: 'context.page' } };
    if (Object.keys(page).length) out.page = page;
  }
  return { ok: true, value: out };
}

/** The host app's page: {title?, summary?}, each clipped (the summary keeps its line breaks, at most 40 lines). null:
 *  not an object, or a field that is not a string. */
export function pickPage(raw: unknown): { title?: string; summary?: string } | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const { title, summary } = raw as Record<string, unknown>;
  if ((title !== undefined && title !== null && typeof title !== 'string') ||
      (summary !== undefined && summary !== null && typeof summary !== 'string')) return null;
  const out: { title?: string; summary?: string } = {};
  const t = clip(title, PAGE_TITLE_MAX);
  if (t) out.title = t;
  if (typeof summary === 'string') {
    const lines = summary.replace(/[\u0000-\u0008\u000b-\u001f\u007f]/g, ' ').split('\n')
      .map((l) => l.replace(/[ \t]+/g, ' ').trim()).filter(Boolean).slice(0, 40).join('\n');
    if (lines) out.summary = lines.length > PAGE_SUMMARY_MAX ? `${lines.slice(0, PAGE_SUMMARY_MAX - 1).trimEnd()}…` : lines;
  }
  return out;
}

// The cards on the person's screen (contract/notes/arturo-screen-context.md): rebuilt from known fields only, every
// string clipped and every list capped, so the block stays small whatever a client sends. The same rules as the
// proxy's _pick_cards (services/arturo); fixture shared with its test: services/arturo/fixtures/screen_cards_cases.json.
const CARD_REF = /^c\d{1,2}$/;
const MAX_CARDS = 12;
const MAX_OPTIONS = 12;

function clip(v: unknown, n: number): string | undefined {
  if (typeof v !== 'string') return undefined;
  const t = v.replace(/\s+/g, ' ').trim();
  if (!t) return undefined;
  return t.length > n ? `${t.slice(0, n - 1)}…` : t;
}

function clipList(v: unknown, n: number): string[] | undefined {
  if (!Array.isArray(v)) return undefined;
  const out = v.map((x) => clip(x, n)).filter((x): x is string => !!x).slice(0, MAX_OPTIONS);
  return out.length ? out : undefined;
}

const smallInt = (v: unknown): number | undefined => (Number.isInteger(v) && (v as number) >= 1 && (v as number) <= 50 ? v as number : undefined);

function put(o: Record<string, unknown>, k: string, v: unknown) { if (v !== undefined) o[k] = v; }

export function pickCards(raw: unknown): Record<string, unknown> | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const src = raw as Record<string, unknown>;
  if (!Array.isArray(src.cards)) return null;
  const cards: Record<string, unknown>[] = [];
  for (const c of src.cards.slice(0, MAX_CARDS)) {
    if (!c || typeof c !== 'object' || Array.isArray(c)) continue;
    const r = c as Record<string, unknown>;
    if (typeof r.ref !== 'string' || !CARD_REF.test(r.ref) || cards.some((x) => x.ref === r.ref)) continue;
    const line = clip(r.line, 200);
    if (line) { cards.push({ ref: r.ref, line }); continue; }
    const out: Record<string, unknown> = { ref: r.ref };
    put(out, 'kind', clip(r.kind, 30)); put(out, 'from', clip(r.from, 60)); put(out, 'state', clip(r.state, 30));
    put(out, 'surface', clip(r.surface, 30)); put(out, 'question', clip(r.question, 300));
    put(out, 'summary', clip(r.summary, 400)); put(out, 'options', clipList(r.options, 100));
    put(out, 'answer', clip(r.answer, 300));
    if (r.part && typeof r.part === 'object' && !Array.isArray(r.part)) {
      const p = r.part as Record<string, unknown>;
      const part: Record<string, unknown> = {};
      put(part, 'n', smallInt(p.n)); put(part, 'of', smallInt(p.of)); put(part, 'question', clip(p.question, 300));
      put(part, 'select', p.select === 'multi' ? 'multi' : p.select === 'single' ? 'single' : undefined);
      put(part, 'options', clipList(p.options, 100)); put(part, 'picked', clipList(p.picked, 100));
      put(part, 'typed', clip(p.typed, 300));
      if (Object.keys(part).length) out.part = part;
    }
    if (out.question || out.part) cards.push(out);
  }
  const focus = typeof src.focus === 'string' && cards.some((x) => x.ref === src.focus) ? src.focus : null;
  return { v: 1, focus, cards };
}

// The choice card this turn's message answers (services/arturo/card_answers.py has the same rules and is the
// authority: it alone knows the card, its options and whether it is still open). Shape checks only, rebuilt from
// known fields.
const CARD_ID_RE = /^[0-9a-f]{8,32}$/;

export function pickCardAnswer(raw: unknown): Picked<{ card_id: string; picks: string[]; words: string }> {
  const bad = { ok: false as const, refusal: { error: 'bad_card_answer', field: 'card_answer' } };
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return bad;
  const src = raw as Record<string, unknown>;
  if (typeof src.card_id !== 'string' || !CARD_ID_RE.test(src.card_id)) return bad;
  const picks = src.picks ?? [];
  if (!Array.isArray(picks) || picks.length > 8 || !picks.every((p) => typeof p === 'string')) return bad;
  const words = src.words ?? '';
  if (typeof words !== 'string' || words.length > 1000) return bad;
  return { ok: true, value: { card_id: src.card_id, picks: picks as string[], words } };
}

export function defaultArturoDeps(): ArturoDeps {
  return {
    enabled: () => loadConfig().arturoEnabled,
    token: gatewayToken,
    fetchJson: async (url, init, timeoutMs) => {
      const r = await fetch(url, { ...init, signal: AbortSignal.timeout(timeoutMs) });
      const body = await r.json().catch(() => ({ ok: false, error: 'bad gateway json' }));
      return { status: r.status, body };
    },
    pipeStream: async (url, headers, body, timeoutMs) => {
      const r = await fetch(url, { method: 'POST', headers, body, signal: AbortSignal.timeout(timeoutMs) });
      return { status: r.status, contentType: r.headers.get('content-type') || '', body: r.body, json: async () => r.json().catch(() => ({ ok: false, error: 'bad gateway json' })) };
    },
    forwardStream: async (url, req, headers, timeoutMs) => {
      // Node 22 fetch: a Readable body needs duplex:'half'. Content-Type carries the multipart boundary.
      const r = await fetch(url, {
        method: 'POST', headers, body: req, duplex: 'half', signal: AbortSignal.timeout(timeoutMs),
      } as RequestInit);
      const body = await r.json().catch(() => ({ ok: false, error: 'bad gateway json' }));
      return { status: r.status, body };
    },
    isAdmin: (req) => tenantScope(req).isAdmin,
    installRole: (req) => installRole(req),
  };
}

export function createArturoRouter(deps: ArturoDeps = defaultArturoDeps()): Router {
  const router = Router();
  // The caller's role on the install: what the install-wide changes (its voice, deleting a chat) are gated on.
  const roleOf = deps.installRole ?? ((req: any) => installRole(req));
  const actorOf = deps.actor ?? ((req: any) => changedBy(req));

  async function forward(res: any, path: string, init: RequestInit, timeoutMs: number, shape: (body: any) => any = (b) => b) {
    const token = deps.token();
    if (!token) { res.status(502).json({ ok: false, error: 'gateway token unavailable' }); return; }
    try {
      const { status, body } = await deps.fetchJson(`${GATEWAY_URL}${path}`, {
        ...init,
        headers: { ...(init.headers || {}), 'Authorization': `Bearer ${token}` },
      }, timeoutMs);
      res.status(status).json(status === 200 ? shape(body) : body);
    } catch (err: any) {
      res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err.message });
    }
  }

  /** Images in the chat on Arturo's thread: each of his replies that names an image or video he may show (his own
   *  roots) carries `image_refs` (one opaque id per path, lib/mediaStore), stamped here as the thread is relayed. The
   *  whole thread is read first (stampWindow), so his ids stay the same however many he names. Only for a viewer who
   *  could open them: the media route checks the caller against agent "arturo", and a client-scoped viewer whose scope
   *  does not include him would get a 404 for every chip, so his thread reaches that viewer unstamped. Fail-open. */
  const refsFor: RefsFor = deps.imageRefs ?? defaultImageRefsFor(dataDir());
  const canSeeMedia = deps.canSeeMedia
    ?? ((req: any, agentId: string) => canPrincipalSeeAgent(principal(req), { id: agentId, tags: defaultResolveTags(agentId) }));
  function stampThreadImages(body: any, req: any): any {
    try {
      if (!body || !Array.isArray(body.turns)) return body;
      if (!canSeeMedia(req, 'arturo')) return body;
      const mine = (t: any) => !!t && t.role !== 'user' && typeof t.content === 'string';
      const perTurn: string[][] = body.turns.map((t: any) => (mine(t) ? findImagePaths(t.content) : []));
      const window = windowFor(refsFor, 'arturo', perTurn, body.turns.map((t: any) => t?.ts));
      const turns = body.turns.map((t: any, i: number) => {
        const paths = perTurn[i];
        if (!paths.length) return t;
        const refs = refsFor('arturo', paths, window);
        return refs.length ? { ...t, image_refs: refs } : t;
      });
      return { ...body, turns };
    } catch { return body; }
  }

  router.post('/text', async (req, res) => {
    const text = String((req.body || {}).text || '').trim();
    if (!text) { res.status(400).json({ ok: false, error: 'text required' }); return; }
    const conversation_id = String((req.body || {}).conversation_id || '').slice(0, 200);
    const upstream: Record<string, unknown> = { text, conversation_id };
    // The client's id for this send (DEC-1791518421640932): the proxy validates it and replays a send it has seen.
    const turnId = (req.body || {}).turn_id;
    if (typeof turnId === 'string' && turnId) upstream.turn_id = turnId.slice(0, 64);
    // An explicit `brain: null` is a default pick and is forwarded as null: the proxy then clears the thread's
    // remembered brain. No field at all (a client that does not pick) leaves that brain as it was.
    if ((req.body || {}).brain === null) upstream.brain = null;
    // A turn from inside a private app (services/arturo/private_scope.py): only `true` is forwarded; the proxy then
    // keeps no words of it. Anything else is no flag (the proxy also decides by the page's app on its own).
    if ((req.body || {}).private === true) upstream.private = true;
    for (const [key, pick] of [['brain', pickBrain], ['context', pickContext], ['card_answer', pickCardAnswer]] as const) {
      const raw = (req.body || {})[key];
      if (raw === undefined || raw === null) continue;
      const picked = pick(raw);
      if (!picked.ok) { res.status(400).json({ ok: false, ...picked.refusal }); return; }
      upstream[key] = picked.value;
    }
    await forward(res, '/arturo/text', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(upstream),
    }, 195000);
  });

  // A turn that died in the operator's browser reports where, so it reaches a log on the box.
  // Only a short, flat record is kept: stage, error, timings, user agent — never message text.
  router.post('/client-log', (req, res) => {
    const b = (req.body && typeof req.body === 'object') ? req.body : {};
    const keep: Record<string, string> = {};
    for (const k of ['stage', 'error', 'stream_error', 'started', 'ms', 'ua', 'at']) {
      if (b[k] !== undefined) keep[k] = String(b[k]).slice(0, 200);
    }
    console.warn(`[arturo-client] ${JSON.stringify(keep)}`);
    res.status(204).end();
  });

  // Start the conversation's warm CLI before its first message, so turn one does not pay for
  // the process start. Fire-and-forget from the page; idempotent on the proxy.
  router.post('/text/prewarm', async (req, res) => {
    const conversation_id = String((req.body || {}).conversation_id || '').slice(0, 200);
    if (!conversation_id) { res.status(400).json({ ok: false, error: 'conversation_id required' }); return; }
    const upstream: Record<string, unknown> = { conversation_id };
    // save_pick: the picker changed; the proxy keeps the brain (null = the default) as this principal's pick.
    if ((req.body || {}).save_pick === true) {
      upstream.save_pick = true;
      if ((req.body || {}).brain === null) upstream.brain = null;
    }
    const raw = (req.body || {}).brain;
    if (raw !== undefined && raw !== null) {
      const picked = pickBrain(raw);
      if (!picked.ok) { res.status(400).json({ ok: false, ...picked.refusal }); return; }
      upstream.brain = picked.value;
    }
    await forward(res, '/arturo/text/prewarm', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(upstream),
    }, 30000);
  });

  /**
   * POST /api/arturo/text/stream — the same turn as /text, as it happens (spec §2.1).
   *
   * Piped, never buffered: `fetchJson` would collect the whole body and hand back one reply,
   * which is the very thing this endpoint exists not to do. flushHeaders sends the SSE head
   * before the first frame, and X-Accel-Buffering stops a proxy re-buffering what we just
   * took care not to buffer.
   */
  router.post('/text/stream', async (req, res) => {
    const text = String((req.body || {}).text || '').trim();
    if (!text) { res.status(400).json({ ok: false, error: 'text required' }); return; }
    const conversation_id = String((req.body || {}).conversation_id || '').slice(0, 200);
    const upstream: Record<string, unknown> = { text, conversation_id };
    // The client's id for this send (DEC-1791518421640932): the proxy validates it and replays a send it has seen.
    const turnId = (req.body || {}).turn_id;
    if (typeof turnId === 'string' && turnId) upstream.turn_id = turnId.slice(0, 64);
    // An explicit `brain: null` is a default pick and is forwarded as null: the proxy then clears the thread's
    // remembered brain. No field at all (a client that does not pick) leaves that brain as it was.
    if ((req.body || {}).brain === null) upstream.brain = null;
    // A turn from inside a private app (services/arturo/private_scope.py): only `true` is forwarded; the proxy then
    // keeps no words of it. Anything else is no flag (the proxy also decides by the page's app on its own).
    if ((req.body || {}).private === true) upstream.private = true;
    for (const [key, pick] of [['brain', pickBrain], ['context', pickContext], ['card_answer', pickCardAnswer]] as const) {
      const raw = (req.body || {})[key];
      if (raw === undefined || raw === null) continue;
      const picked = pick(raw);
      if (!picked.ok) { res.status(400).json({ ok: false, ...picked.refusal }); return; }
      upstream[key] = picked.value;
    }
    const token = deps.token();
    if (!token) { res.status(502).json({ ok: false, error: 'gateway token unavailable' }); return; }
    if (!deps.pipeStream) { res.status(500).json({ ok: false, error: 'streaming unavailable' }); return; }
    try {
      const up = await deps.pipeStream(`${GATEWAY_URL}/arturo/text/stream`, {
        'Content-Type': 'application/json', 'Authorization': `Bearer ${token}`,
      }, JSON.stringify(upstream), 195000);
      if (up.status !== 200 || !up.contentType.includes('text/event-stream')) {
        // A refusal is ordinary JSON — the client never opened a stream, so answer like /text.
        res.status(up.status).json(await up.json());
        return;
      }
      res.status(200);
      res.setHeader('Content-Type', 'text/event-stream');
      res.setHeader('Cache-Control', 'no-cache');
      res.setHeader('X-Accel-Buffering', 'no');
      res.setHeader('Connection', 'keep-alive');
      res.flushHeaders?.();
      if (!up.body) { res.end(); return; }
      const reader = (up.body as ReadableStream<Uint8Array>).getReader();
      // The client going away must reach the CLI at the far end, not leak a subprocess.
      let aborted = false;
      res.on('close', () => { aborted = true; void reader.cancel().catch(() => {}); });
      for (;;) {
        const { done, value } = await reader.read();
        if (done || aborted) break;
        res.write(Buffer.from(value));
      }
      res.end();
    } catch (err: any) {
      if (res.headersSent) { res.end(); return; }
      res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err.message });
    }
  });

  // Item C — web dictation tier 2: the browser records (MediaRecorder) and the box transcribes
  // (local faster-whisper, no vendor key). Multipart streams through untouched; express.json only
  // parses application/json so it never touches this body. 40 s > gateway 35 s > proxy 25 s.
  router.post('/transcribe', async (req, res) => {
    const token = deps.token();
    if (!token) { res.status(502).json({ ok: false, error: 'gateway token unavailable' }); return; }
    const ct = String(req.headers['content-type'] || '');
    if (!ct.startsWith('multipart/form-data')) { res.status(400).json({ ok: false, error: 'multipart body required' }); return; }
    const headers: Record<string, string> = { 'Authorization': `Bearer ${token}`, 'Content-Type': ct };
    if (req.headers['content-length']) headers['Content-Length'] = String(req.headers['content-length']);
    try {
      const { status, body } = await deps.forwardStream(`${GATEWAY_URL}/arturo/transcribe`, req, headers, 40000);
      res.status(status).json(body);
    } catch (err: any) {
      res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err.message });
    }
  });

  router.get('/health', async (_req, res) => {
    // A disabled optional service is neither booting nor unreachable. Returning a
    // named state lets the home page stop its retry loop and tell the operator
    // what they configured, rather than showing "starting" forever.
    if (deps.enabled && !deps.enabled()) {
      res.status(503).json({ ok: false, error: 'arturo_disabled', disabled: true });
      return;
    }
    await forward(res, '/arturo/health', { method: 'GET' }, 6000);
  });

  // G20 — the thread list. Summaries only: the switcher renders without loading a transcript.
  router.get('/threads', async (req, res) => {
    const q = new URLSearchParams();
    for (const key of ['limit', 'offset']) {
      const v = req.query[key];
      if (v !== undefined) q.set(key, String(v));
    }
    const suffix = q.toString() ? `?${q}` : '';
    await forward(res, `/arturo/threads${suffix}`, { method: 'GET' }, 10000);
  });

  // G20 — one thread with its turns. The id is operator data, so it is escaped, not pasted.
  router.get('/threads/:id', async (req, res) => {
    const id = encodeURIComponent(String(req.params.id || '').slice(0, 200));
    if (!id) { res.status(400).json({ ok: false, error: 'thread id required' }); return; }
    // ?turn=<id>: one send's fate (running | done | lost | unknown), the read-back after a dropped turn.
    const turn = req.query.turn;
    // ?jobs=1: the job tray's poll (this thread's running and just-finished background jobs).
    // ?before=<seq>&limit=<n>: a long thread a page at a time (the turns older than seq `before`, or with `limit`
    // alone the newest n), each with its seq, plus has_older and oldest_seq. Whole numbers only.
    const page = new URLSearchParams();
    for (const key of ['before', 'limit']) {
      const v = req.query[key];
      if (typeof v === 'string' && /^\d{1,12}$/.test(v)) page.set(key, v);
    }
    // ?facts=1: the delete dialog's list of the facts first learned in this chat.
    const suffix = typeof turn === 'string' && turn ? `?turn=${encodeURIComponent(turn.slice(0, 64))}`
      : req.query.jobs ? '?jobs=1' : req.query.facts ? '?facts=1' : page.toString() ? `?${page}` : '';
    await forward(res, `/arturo/threads/${id}${suffix}`, { method: 'GET' }, 10000, (b) => stampThreadImages(b, req));
  });

  // Rename a chat. One line, at most THREAD_TITLE_MAX characters once its whitespace is collapsed (Arturo's
  // thread_store keeps it that way); '' puts the auto-title back. Only the title is passed on.
  router.patch('/threads/:id', async (req, res) => {
    const id = encodeURIComponent(String(req.params.id || '').slice(0, 200));
    if (!id) { res.status(400).json({ ok: false, error: 'thread id required' }); return; }
    const title = (req.body || {}).title;
    if (typeof title !== 'string') { res.status(400).json({ ok: false, error: 'title required' }); return; }
    const clean = normalizeThreadTitle(title);
    if (Array.from(clean).length > THREAD_TITLE_MAX) {   // characters, as Arturo counts them (not UTF-16 units)
      res.status(400).json({ ok: false, error: `title longer than ${THREAD_TITLE_MAX} characters` });
      return;
    }
    await forward(res, `/arturo/threads/${id}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ title: clean }),
    }, 10000);
  });

  // Delete a chat and every copy of it (Arturo's threads.db, its unified log lines, recall queries, call journals).
  // Admin only, like the install's own settings. ?forget_facts=1 (and nothing else) also forgets the facts first
  // learned in it.
  router.delete('/threads/:id', async (req, res) => {
    const id = encodeURIComponent(String(req.params.id || '').slice(0, 200));
    if (!id) { res.status(400).json({ ok: false, error: 'thread id required' }); return; }
    if (roleOf(req) !== 'admin') { res.status(403).json({ ok: false, error: 'Only an admin can delete a chat' }); return; }
    // Who asked goes with it, for Arturo's delete log (id, time, who; never the words).
    const q = new URLSearchParams();
    if (req.query.forget_facts === '1') q.set('forget_facts', '1');
    const by = String(actorOf(req) || '').trim().replace(/\s+/g, '_');   // a display name with spaces still logs
    if (/^[A-Za-z0-9@._+-]{1,120}$/.test(by)) q.set('by', by);
    await forward(res, `/arturo/threads/${id}${q.toString() ? `?${q}` : ''}`, { method: 'DELETE' }, 25000);
  });

  // Stop a background job from the tray.
  router.post('/threads/:id/jobs/:jobId/cancel', async (req, res) => {
    const id = encodeURIComponent(String(req.params.id || '').slice(0, 200));
    const jobId = String(req.params.jobId || '');
    if (!id || !/^job_[0-9a-f]{6,32}$/.test(jobId)) { res.status(400).json({ ok: false, error: 'bad job id' }); return; }
    await forward(res, `/arturo/threads/${id}/jobs/${jobId}/cancel`, { method: 'POST' }, 10000);
  });

  // Close one of Arturo's choice cards without answering it (it stays in the thread, marked dismissed).
  router.post('/threads/:id/cards/:cardId/dismiss', async (req, res) => {
    const id = encodeURIComponent(String(req.params.id || '').slice(0, 200));
    const cardId = String(req.params.cardId || '');
    if (!id || !/^[0-9a-f]{8,32}$/.test(cardId)) { res.status(400).json({ ok: false, error: 'bad card id' }); return; }
    await forward(res, `/arturo/threads/${id}/cards/${cardId}/dismiss`, { method: 'POST' }, 10000);
  });

  // The voice picker: the same server rows and the same validated PUT the phone's settings use. The
  // provider keys stay on the server (its own key check decides what is available); only names,
  // ids and availability come back. Only the vendor and the voice id are passed on, never the
  // client's own fields, so the server's record of who changed it is its own.
  const vendorQuery = (raw: unknown) => {
    const v = typeof raw === 'string' ? raw : '';
    return /^[a-z0-9_-]{1,32}$/.test(v) ? `?vendor=${v}` : '';
  };
  // An agent's own voice (voice_choice.py: with none, the agent uses the install's): the agent id, checked here
  // too, appended to whatever query is already built.
  const VOICE_AGENT_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
  const voiceAgent = (raw: unknown) => (typeof raw === 'string' && VOICE_AGENT_RE.test(raw) ? raw : null);
  const withAgent = (q: string, agent: string | null) => (agent ? `${q}${q ? '&' : '?'}agent=${agent}` : q);
  router.get('/ptt/vendor', async (_req, res) => {
    await forward(res, '/arturo/ptt/vendor', { method: 'GET' }, 10000);
  });
  router.get('/ptt/voices', async (req, res) => {
    await forward(res, `/arturo/ptt/voices${vendorQuery(req.query.vendor)}`, { method: 'GET' }, 25000);
  });
  router.get('/ptt/voice', async (req, res) => {
    await forward(res, `/arturo/ptt/voice${withAgent(vendorQuery(req.query.vendor), voiceAgent(req.query.agent))}`, { method: 'GET' }, 10000);
  });
  // Anyone who can open the dashboard may read or change any agent's own voice for now: there is no per-agent ownership
  // yet. The install's voice (no agent) is every agent's default, so only an admin changes it (Settings phase 1, the same
  // rule as PUT /api/settings/voice.defaultVoice). (The gateway still scopes paired devices; this API holds a bearer with
  // every scope.)
  router.put('/ptt/voice', async (req, res) => {
    const { vendor, voice_id, agent: rawAgent } = (req.body || {}) as Record<string, unknown>;
    if (typeof vendor !== 'string' || typeof voice_id !== 'string' || !vendor || !voice_id
        || vendor.length > 32 || voice_id.length > 200) {
      res.status(400).json({ ok: false, error: 'vendor and voice_id required' });
      return;
    }
    const agent = voiceAgent(rawAgent);
    if (rawAgent !== undefined && rawAgent !== null && rawAgent !== '' && !agent) {
      res.status(400).json({ ok: false, error: 'agent must be an agent id' });
      return;
    }
    if (!agent && roleOf(req) !== 'admin') {
      res.status(403).json({ ok: false, error: "Only an admin can change the install's voice" });
      return;
    }
    await forward(res, '/arturo/ptt/voice', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ vendor, voice_id, ...(agent ? { agent } : {}) }),
    }, 10000);
  });
  router.delete('/ptt/voice', async (req, res) => {
    const agent = voiceAgent(req.query.agent);
    const q = vendorQuery(req.query.vendor);
    if (!agent || !q) { res.status(400).json({ ok: false, error: 'vendor and agent required' }); return; }
    await forward(res, `/arturo/ptt/voice${withAgent(q, agent)}`, { method: 'DELETE' }, 10000);
  });

  // Avatar looks, keyed by agent id (services/arturo/avatar_choice.py). Like the voice, anyone may change one for
  // now. The values are checked here too, so a bad one never leaves this process, and only the known fields are
  // passed on.
  const agentParam = (raw: unknown) => {
    const v = typeof raw === 'string' ? raw : '';
    return AVATAR_AGENT_RE.test(v) ? v : null;
  };
  router.get('/avatars', async (_req, res) => {
    await forward(res, '/arturo/avatars', { method: 'GET' }, 10000);
  });
  router.get('/avatar', async (req, res) => {
    const agent = agentParam(req.query.agent);
    if (!agent) { res.status(400).json({ ok: false, error: 'agent required' }); return; }
    await forward(res, `/arturo/avatar?agent=${encodeURIComponent(agent)}`, { method: 'GET' }, 10000);
  });
  router.put('/avatar', async (req, res) => {
    const picked = pickAvatar(req.body);
    if (!picked.ok) { res.status(400).json({ ok: false, error: picked.error }); return; }
    await forward(res, '/arturo/avatar', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(picked.value),
    }, 10000);
  });
  router.delete('/avatar', async (req, res) => {
    const agent = agentParam(req.query.agent);
    if (!agent) { res.status(400).json({ ok: false, error: 'agent required' }); return; }
    await forward(res, `/arturo/avatar?agent=${encodeURIComponent(agent)}`, { method: 'DELETE' }, 10000);
  });

  // The assistant's name on this install ("Arturo" until renamed; the id stays "arturo"). Anyone may read or change
  // it for now. Only the name is passed on; Arturo's assistant_name.py decides what a valid name is (it goes into
  // the assistant's own instructions).
  router.get('/name', async (_req, res) => {
    await forward(res, '/arturo/assistant/name', { method: 'GET' }, 10000);
  });
  router.put('/name', async (req, res) => {
    const name = req.body?.name;
    if (typeof name !== 'string' || !name.trim() || name.length > 64) { res.status(400).json({ ok: false, error: 'name required' }); return; }
    await forward(res, '/arturo/assistant/name', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }),
    }, 10000);
  });
  router.delete('/name', async (_req, res) => {
    await forward(res, '/arturo/assistant/name', { method: 'DELETE' }, 10000);
  });

  return router;
}

// A chat's title (services/arturo/thread_store.py TITLE_MAX and normalize_title): one line, at most this long.
export const THREAD_TITLE_MAX = 80;
export function normalizeThreadTitle(raw: string): string {
  return raw.split(/\s+/).filter(Boolean).join(' ');
}

// The allowed avatar values, as the dashboard's avatarCore.ts and Arturo's avatar_choice.py have them (the
// route test reads avatarCore.ts so these cannot drift).
export const AVATAR_SHAPES = ['circle', 'square', 'pill', 'hexagon', 'heart', 'droplet', 'star', 'pebble',
  'gumdrop', 'bean', 'cloud', 'bunny', 'kitty', 'egg', 'flower', 'sprout'] as const;
export const AVATAR_COLORS = ['ink', '#E5243B', '#FF7A1A', '#FFC61A', '#1FA855', '#00A6A0', '#1E6BE6',
  '#4B3FD8', '#8B2FE0', '#D61F8C', '#FF4F8B', '#2C2E3B'] as const;
export const AVATAR_EYES = ['auto', 'black', 'white'] as const;
export const AVATAR_EYE_STYLES = ['capsule', 'round', 'dot'] as const;
const AVATAR_AGENT_RE = /^[A-Za-z0-9_.:-]{1,80}$/;

export type AvatarPick = { ok: true; value: { agent: string; shape?: string; color?: string; eyeColor?: string; eyeStyle?: string } } | { ok: false; error: string };
export function pickAvatar(raw: unknown): AvatarPick {
  if (!raw || typeof raw !== 'object') return { ok: false, error: 'a JSON body is required' };
  const r = raw as Record<string, unknown>;
  const agent = typeof r.agent === 'string' ? r.agent : '';
  if (!AVATAR_AGENT_RE.test(agent)) return { ok: false, error: 'agent required' };
  const out: { agent: string; shape?: string; color?: string; eyeColor?: string; eyeStyle?: string } = { agent };
  if (r.shape !== undefined) {
    if (typeof r.shape !== 'string' || !(AVATAR_SHAPES as readonly string[]).includes(r.shape)) return { ok: false, error: 'unknown shape' };
    out.shape = r.shape;
  }
  if (r.color !== undefined) {
    const c = typeof r.color === 'string' ? (r.color.toLowerCase() === 'ink' ? 'ink' : r.color.toUpperCase()) : '';
    if (!(AVATAR_COLORS as readonly string[]).includes(c)) return { ok: false, error: 'color must be ink or a Bold palette colour' };
    out.color = c;
  }
  if (r.eyeColor !== undefined) {
    if (typeof r.eyeColor !== 'string' || !(AVATAR_EYES as readonly string[]).includes(r.eyeColor)) return { ok: false, error: 'eyeColor must be auto, black or white' };
    out.eyeColor = r.eyeColor;
  }
  if (r.eyeStyle !== undefined) {
    if (typeof r.eyeStyle !== 'string' || !(AVATAR_EYE_STYLES as readonly string[]).includes(r.eyeStyle)) return { ok: false, error: 'eyeStyle must be capsule, round or dot' };
    out.eyeStyle = r.eyeStyle;
  }
  if (!out.shape && !out.color && !out.eyeColor && !out.eyeStyle) return { ok: false, error: 'nothing to change' };
  return { ok: true, value: out };
}

export default createArturoRouter();
