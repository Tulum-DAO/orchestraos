/**
 * The "While you were away" card for the web dashboard (RFC 0002, docs/rfcs/0002-away-card.md).
 *
 *   GET  /api/away?anchor=action|screen[&agent=<id>][&since=<iso>]  -> gateway GET /away (with agent: that agent's
 *        card; with since: what happened since the client's last-presence time, Shaw rule 2). The gateway builds the
 *        whole card (scripts/away.py), replies included, so the web and the apps get the same body.
 *   POST /api/presence {client_id, label}  -> gateway POST /presence {"foreground": true, "surface": "web", ...}
 *
 * The "Now" tray (contract now-tray v1.4; the gateway builds and holds it all, scripts/away.py tray):
 *   GET  /api/away/tray[?agent=<id>]                     -> gateway GET /away/tray (the same object GET /away's `tray`)
 *   GET  /api/away/look                                   -> gateway GET /away/look {last_look, device}
 *   POST /api/away/look {reason}                          -> gateway POST /away/look {reason}, X-Surface: web
 *   POST /api/away/tray/act {item_id, action, until?, reason?} -> gateway POST /away/tray/act (those keys only)
 *        -> {ok, item_id, state}: done | dismissed | snoozed (+ until) | less_like_this | accepted, or "gone" when the
 *        item has already left the tray (answered or dismissed elsewhere): nothing is stored, the client drops it.
 *        404 only for a malformed id or an unknown item type.
 *   GET  /api/away/tray/person/:personId                  -> gateway GET /away/tray/person/<id>
 *   GET  /api/away/tray/backlog[?offset=&limit=]           -> gateway GET /away/tray/backlog
 * Person briefs (contract now-tray v1.6; the gateway reads intake-dev's accountability.briefs):
 *   GET  /api/brief/:key                                  -> gateway GET /brief/<key> (read-only; any spelling of the
 *        person's key). 404 {ok: false, error} when there is none, or the gateway has no briefs yet.
 *   POST /api/brief/:key/seen                             -> gateway POST /brief/<key>/seen: send it when the brief
 *        is actually OPENED, never on a prefetch; it stamps last_seen and returns the brief.
 * The web holds the fleet bearer, so the gateway stamps no device for it (never a device the browser names).
 *
 * Thin bearer-holding forwarders: the browser never sees the gateway token, and the web dashboard carries no
 * device token, so presence is keyed on surface "web" + the browser's own client_id (webos-dev's option a).
 * Only foreground, surface, client_id and label are forwarded; "viewing" never rides this route, so a
 * presence report from here can never move park-idle's focus.
 */
import { Router } from 'express';
import { readGatewayToken } from '../lib/gateway-token.js';
import { gatewayUrl } from '../lib/gateway-url.js';

export interface AwayDeps {
  token: () => string;
  gatewayUrl: () => string;
  fetchJson: (url: string, init: RequestInit, timeoutMs: number) => Promise<{ status: number; body: any }>;
}

export function defaultAwayDeps(): AwayDeps {
  return {
    token: readGatewayToken,
    gatewayUrl: () => gatewayUrl(),
    fetchJson: async (url, init, timeoutMs) => {
      const r = await fetch(url, { ...init, signal: AbortSignal.timeout(timeoutMs) });
      const body = await r.json().catch(() => ({ ok: false, error: 'bad gateway json' }));
      return { status: r.status, body };
    },
  };
}

const ANCHORS = new Set(['action', 'screen']);
/** An agent id, as the gateway's handle_away accepts it. */
const AGENT_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/;
/** An ISO time that names its zone. */
const ZONED = /(?:Z|[+-]\d{2}:?\d{2})$/;
/** The Now tray's look reasons, act actions, item ids and person ids, as the gateway accepts them (scripts/away.py). */
const LOOK_REASONS = new Set(['foreground', 'tray_open', 'send', 'chat', 'close']);
const ACT_ACTIONS = new Set(['done', 'dismiss', 'snooze', 'less_like_this', 'accept_offer']);
const ITEM_ID = /^(?:away|meeting|obligation|card|in_motion|backlog|person_more|card_fold|person):[A-Za-z0-9._:@+-]{1,200}$/;
const PERSON_ID = /^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$/;
/** A person brief's key in any spelling, as the gateway's /brief routes accept it (_BRIEF_KEY_RE): a letter or digit
 *  of any script first, then letters, digits, spaces and a few name marks; never a slash or a control character. */
const PERSON_KEY = /^[\p{L}\p{N}][\p{L}\p{N}_ .'@+,-]{0,127}$/u;

function cut(v: unknown, n: number): string | undefined {
  if (typeof v !== 'string') return undefined;
  const s = v.trim().slice(0, n);
  return s || undefined;
}

export function createAwayRouter(deps: AwayDeps = defaultAwayDeps()): Router {
  const router = Router();

  async function forward(res: any, path: string, init: RequestInit) {
    const token = deps.token();
    if (!token) { res.status(502).json({ ok: false, error: 'gateway token unavailable' }); return; }
    try {
      const { status, body } = await deps.fetchJson(`${deps.gatewayUrl()}${path}`, {
        ...init, headers: { ...(init.headers || {}), Authorization: `Bearer ${token}` },
      }, 10000);
      res.status(status).json(body);
    } catch (err: any) {
      res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err?.message });
    }
  }

  router.get('/away', async (req, res) => {
    const anchor = String(req.query.anchor || 'action');
    if (!ANCHORS.has(anchor)) { res.status(400).json({ ok: false, error: 'anchor must be action or screen' }); return; }
    // ?agent=<id>: that agent's card (your last action toward it, its own items); absent = the fleet card. Send the
    // registry id (the /agents row id); any of its generations' session names (<id>-gN) asks for the same seat.
    const agent = req.query.agent;
    if (agent !== undefined && (typeof agent !== 'string' || !AGENT_ID.test(agent))) {
      res.status(400).json({ ok: false, error: 'agent must be an agent id' }); return;
    }
    // ?since=<iso>: the client's last-presence time (Shaw rule 2); the gateway counts what happened from then.
    const since = req.query.since;
    // With a zone: an unzoned time is UTC to the gateway and local time to Date.parse.
    if (since !== undefined && (typeof since !== 'string' || since.length > 64 || !ZONED.test(since)
        || !Number.isFinite(Date.parse(since)))) {
      res.status(400).json({ ok: false, error: 'since must be an ISO 8601 time with a zone' }); return;
    }
    const one = typeof agent === 'string' ? `&agent=${encodeURIComponent(agent)}` : '';
    const from = typeof since === 'string' ? `&since=${encodeURIComponent(since)}` : '';
    await forward(res, `/away?anchor=${anchor}${one}${from}`, { method: 'GET' });
  });

  router.post('/presence', async (req, res) => {
    const b = (req.body && typeof req.body === 'object') ? req.body : {};
    const body = { foreground: true, surface: 'web', client_id: cut(b.client_id, 64), label: cut(b.label, 64) };
    await forward(res, '/presence', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
  });

  // ---- the Now tray: thin forwarders; the gateway validates everything again and owns the state ----------------

  router.get('/away/tray', async (req, res) => {
    const agent = req.query.agent;
    if (agent !== undefined && (typeof agent !== 'string' || !AGENT_ID.test(agent))) {
      res.status(400).json({ ok: false, error: 'agent must be an agent id' }); return;
    }
    const one = typeof agent === 'string' ? `?agent=${encodeURIComponent(agent)}` : '';
    await forward(res, `/away/tray${one}`, { method: 'GET' });
  });

  router.get('/away/look', async (_req, res) => {
    await forward(res, '/away/look', { method: 'GET' });
  });

  router.post('/away/look', async (req, res) => {
    const b = (req.body && typeof req.body === 'object') ? req.body : {};
    const reason = b.reason === undefined ? 'foreground' : b.reason;
    if (typeof reason !== 'string' || !LOOK_REASONS.has(reason)) {
      res.status(400).json({ ok: false, error: `reason must be one of ${[...LOOK_REASONS].join(' | ')}` }); return;
    }
    await forward(res, '/away/look', {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Surface': 'web' },
      body: JSON.stringify({ reason }),
    });
  });

  router.post('/away/tray/act', async (req, res) => {
    const b = (req.body && typeof req.body === 'object') ? req.body : {};
    if (typeof b.item_id !== 'string' || !ITEM_ID.test(b.item_id) || typeof b.action !== 'string'
        || !ACT_ACTIONS.has(b.action)) {
      res.status(400).json({ ok: false, error: 'item_id and action are required' }); return;
    }
    // A person row offers open + snooze only (v1.6): its id never changes, so a hiding act would hide that person for
    // good. The gateway refuses it too (away.SNOOZE_ONLY_TYPES).
    if (b.item_id.startsWith('person:') && b.action !== 'snooze') {
      res.status(400).json({ ok: false, error: 'a person row takes snooze only' }); return;
    }
    const body: Record<string, string> = { item_id: b.item_id, action: b.action };
    const until = cut(b.until, 64);
    const reason = cut(b.reason, 32);
    if (until) body.until = until;
    if (reason) body.reason = reason;
    await forward(res, '/away/tray/act', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
  });

  router.get('/away/tray/person/:personId', async (req, res) => {
    const pid = String(req.params.personId || '');
    if (!PERSON_ID.test(pid)) { res.status(400).json({ ok: false, error: 'person_id must be a person id' }); return; }
    await forward(res, `/away/tray/person/${encodeURIComponent(pid)}`, { method: 'GET' });
  });

  router.get('/away/tray/backlog', async (req, res) => {
    const q = new URLSearchParams();
    for (const k of ['offset', 'limit']) {
      const v = req.query[k];
      if (v === undefined) continue;
      if (typeof v !== 'string' || !/^\d{1,4}$/.test(v)) {
        res.status(400).json({ ok: false, error: 'offset and limit must be integers' }); return;
      }
      q.set(k, v);
    }
    const qs = q.toString();
    await forward(res, `/away/tray/backlog${qs ? `?${qs}` : ''}`, { method: 'GET' });
  });

  // ---- person briefs (v1.6): thin forwarders; the gateway checks the key again and reads the register ----------

  function briefKey(req: any, res: any): string | null {
    const key = String(req.params.key || '');
    if (!PERSON_KEY.test(key)) { res.status(400).json({ ok: false, error: "person_key must be a person's name or key" }); return null; }
    return key;
  }

  router.get('/brief/:key', async (req, res) => {
    const key = briefKey(req, res);
    if (key === null) return;
    await forward(res, `/brief/${encodeURIComponent(key)}`, { method: 'GET' });
  });

  router.post('/brief/:key/seen', async (req, res) => {
    const key = briefKey(req, res);
    if (key === null) return;
    await forward(res, `/brief/${encodeURIComponent(key)}/seen`, { method: 'POST' });
  });

  return router;
}

export default createAwayRouter();
