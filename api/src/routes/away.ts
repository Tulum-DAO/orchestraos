/**
 * The "While you were away" card for the web dashboard (RFC 0002, docs/rfcs/0002-away-card.md).
 *
 *   GET  /api/away?anchor=action|screen[&agent=<id>]  -> gateway GET /away (with agent: that agent's card)
 *   POST /api/presence {client_id, label}  -> gateway POST /presence {"foreground": true, "surface": "web", ...}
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
    const one = typeof agent === 'string' ? `&agent=${encodeURIComponent(agent)}` : '';
    await forward(res, `/away?anchor=${anchor}${one}`, { method: 'GET' });
  });

  router.post('/presence', async (req, res) => {
    const b = (req.body && typeof req.body === 'object') ? req.body : {};
    const body = { foreground: true, surface: 'web', client_id: cut(b.client_id, 64), label: cut(b.label, 64) };
    await forward(res, '/presence', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
  });

  return router;
}

export default createAwayRouter();
