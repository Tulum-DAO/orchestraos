/**
 * claude-auth.ts — sign the server back in to Claude from the web (gm GO msg_1f198542).
 *
 * The gateway does the work (GET /auth/status, POST /auth/start, POST /auth/code: it runs `claude auth login` itself
 * and types the code into that process). This router is the web's way in: an install admin only (an unscoped
 * principal AND installRole admin, as every admin-only route here), forwarded with the server bearer, which the
 * gateway accepts on /auth/* only from this API process. The code is never logged: this router is mounted BEFORE the
 * app's global express.json (whose error on a malformed body quotes part of it into api.log, see routes/secrets.ts),
 * reads the code body raw after the admin check, parses it in a try, and passes only {episode, code} on. Errors: not
 * an admin 403 (no gateway call, so no sign-in starts); a bad body 422; gateway down 502; the gateway's own
 * 200/409/422 bodies pass through unchanged.
 */
import express, { Router, type Request, type Response } from 'express';
import { readGatewayToken } from '../lib/gateway-token.js';
import { gatewayUrl } from '../lib/gateway-url.js';
import { principal as defaultPrincipal, installRole, type InstallRole, type Principal } from '../lib/principal.js';
import { isUnscopedAdmin } from '../lib/approval-scope.js';

export interface ClaudeAuthDeps {
  token: () => string;
  gatewayUrl: () => string;
  fetchJson: (url: string, init: RequestInit, timeoutMs: number) => Promise<{ status: number; body: any }>;
  principal: (req: Request) => Principal | null;
  role: (req: Request) => InstallRole;
}

export function defaultClaudeAuthDeps(): ClaudeAuthDeps {
  return {
    token: readGatewayToken,
    gatewayUrl: () => gatewayUrl(),
    fetchJson: async (url, init, timeoutMs) => {
      const r = await fetch(url, { ...init, signal: AbortSignal.timeout(timeoutMs) });
      const body = await r.json().catch(() => ({ ok: false, error: 'bad gateway json' }));
      return { status: r.status, body };
    },
    principal: defaultPrincipal,
    role: (req) => installRole(req),
  };
}

export const NOT_ADMIN = { ok: false, error: "This device can't do this; use an admin device." };
/** The code POST waits for the sign-in to finish and for a real Claude answer (the gateway's own limits are 90 s
 *  each), so it gets more time than a read. */
const TIMEOUT_MS = { status: 10000, start: 45000, code: 200000 } as const;

export function createClaudeAuthRouter(deps: ClaudeAuthDeps = defaultClaudeAuthDeps()): Router {
  const router = Router();

  function admin(req: Request, res: Response): boolean {
    const p = deps.principal(req);
    if (!p) { res.status(401).json({ ok: false, error: 'unauthorized' }); return false; }
    if (!(isUnscopedAdmin(p) && deps.role(req) === 'admin')) { res.status(403).json(NOT_ADMIN); return false; }
    return true;
  }

  async function gateway(res: Response, path: string, init: RequestInit, timeoutMs: number): Promise<void> {
    const token = deps.token();
    if (!token) { res.status(502).json({ ok: false, error: 'gateway token unavailable' }); return; }
    try {
      const g = await deps.fetchJson(`${deps.gatewayUrl()}${path}`, {
        ...init, headers: { ...(init.headers || {}), Authorization: `Bearer ${token}` },
      }, timeoutMs);
      res.status(g.status).json(g.body);
    } catch {
      res.status(502).json({ ok: false, error: 'gateway unreachable' });
    }
  }

  router.get('/status', async (req, res) => {
    if (!admin(req, res)) return;
    await gateway(res, '/auth/status', { method: 'GET' }, TIMEOUT_MS.status);
  });

  router.post('/start', async (req, res) => {
    if (!admin(req, res)) return;
    await gateway(res, '/auth/start', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' },
      TIMEOUT_MS.start);
  });

  const raw = express.raw({ type: () => true, limit: '8kb' });
  router.post('/code', (req, res, next) => { if (admin(req, res)) next(); }, raw, async (req, res) => {
    let b: any = null;
    try { b = JSON.parse((Buffer.isBuffer(req.body) ? req.body : Buffer.alloc(0)).toString('utf8')); } catch { b = null; }
    if (!b || typeof b !== 'object') {
      res.status(422).json({ result: 'failed', reason: 'Send the episode and the code.' }); return;
    }
    const body = JSON.stringify({ episode: typeof b.episode === 'string' ? b.episode : '',
                                  code: typeof b.code === 'string' ? b.code : '' });
    await gateway(res, '/auth/code', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body },
      TIMEOUT_MS.code);
  });

  return router;
}
