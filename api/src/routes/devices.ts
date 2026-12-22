/**
 * devices.ts — the install's paired devices, for the owner (gm msg_3b38a0a9): the list with Revoke, and "pair this
 * phone as admin", so the phone's own Sign in to Claude sheet (gateway /auth/*, #978) has a device token that carries
 * `admin` itself.
 *
 *   GET  /api/devices            -> {devices: [{id, label, scopes, minted_by, created_at, last_seen_at, revoked_at}]}
 *   POST /api/devices/pair-code  -> 200 {pair_token, expires_at, label, scopes} | 403 | 409 (a phone or code is live)
 *   POST /api/devices/:id/revoke -> 200 {id, revoked} | 403 | 404 | 409; after a 200 it asks the gateway for the
 *                                   plain-words receipt (POST /device/revoked), without waiting for it
 *
 * Install admin only (an unscoped principal AND installRole admin): a member, partner or client-scoped caller is
 * refused here and the core never runs. The core (scripts/device_pair.py) then refuses any agent: its own process
 * chain, and the HTTP peer this route passes (--peer, the check reopen-voice uses). The pair token is returned once,
 * in this response only: it is never logged, and the device is minted only when the phone redeems the code.
 */
import { execFile } from 'child_process';
import { join } from 'path';
import { Router, type Request, type Response } from 'express';
import { CODE_ROOT } from '../lib/codeRoot.js';
import { readGatewayToken } from '../lib/gateway-token.js';
import { gatewayUrl } from '../lib/gateway-url.js';
import { principal as defaultPrincipal, installRole, type InstallRole, type Principal } from '../lib/principal.js';
import { isUnscopedAdmin } from '../lib/approval-scope.js';
import { answerPeer, type AnswerPeer } from './_canonical-approvals.js';

const SCRIPTS = process.env.ORCHESTRA_SCRIPTS_DIR || join(CODE_ROOT, 'scripts');
const DEVICE_PAIR = join(SCRIPTS, 'device_pair.py');
const DEVICE_ID = /^[0-9a-f]{16}$/;

export interface DevicesDeps {
  principal: (req: Request) => Principal | null;
  role: (req: Request) => InstallRole;
  /** Run the core with these args; resolves its JSON verdict ({status, ...}). */
  run: (args: string[]) => Promise<Record<string, unknown>>;
  /** Ask the gateway for the revoke receipt. Never throws; the revoke's answer never waits on it. */
  notifyRevoked: (id: string) => Promise<void>;
}

export function runDevicePair(args: string[], script: string = DEVICE_PAIR): Promise<Record<string, unknown>> {
  return new Promise((resolve) => {
    execFile('python3', [script, ...args], { timeout: 20000, encoding: 'utf-8' }, (err, stdout) => {
      try {
        const v = JSON.parse(String(stdout || '').trim());
        if (v && typeof v === 'object' && !Array.isArray(v)) { resolve(v); return; }
      } catch { /* not a verdict */ }
      // No details: stdout may hold a pair token on a half-printed success.
      console.error(`[devices] device_pair ${args[0]} failed: ${err ? (err as any).code ?? 'error' : 'no verdict'}`);
      resolve({ ok: false, status: 502, error: 'The device service did not answer. Try again.' });
    });
  });
}

/** POST gateway /device/revoked with the server bearer (the gateway takes it only from this API process). The push
 *  runs in the gateway, which caches the APNs provider token (a token per revoke here would trip Apple's limit). */
export async function notifyRevoked(
  id: string,
  opts: { token?: () => string; url?: () => string; timeoutMs?: number } = {},
): Promise<void> {
  const token = (opts.token ?? readGatewayToken)();
  if (!token) { console.error('[devices] revoke receipt not asked: gateway token unavailable'); return; }
  try {
    const r = await fetch(`${(opts.url ?? (() => gatewayUrl()))()}/device/revoked`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
      body: JSON.stringify({ device_id: id }),
      signal: AbortSignal.timeout(opts.timeoutMs ?? 5000),
    });
    if (r.status !== 202) console.error(`[devices] revoke receipt not queued: gateway ${r.status}`);
  } catch {
    console.error('[devices] revoke receipt not asked: gateway unreachable');
  }
}

export function defaultDevicesDeps(): DevicesDeps {
  return { principal: defaultPrincipal, role: (req) => installRole(req), run: runDevicePair, notifyRevoked: (id) => notifyRevoked(id) };
}

/** The core's argv for a person's act: their login (audit only) and the HTTP peer, always (a missing socket reads as
 *  unknown in the core, never as a person). */
export function personArgs(login: string, peer: AnswerPeer): string[] {
  const out = [`--login=${login}`, '--peer', peer.peer || 'unknown'];
  if (peer.forwardedPeer) out.push('--forwarded-peer', peer.forwardedPeer);
  if (peer.forwardedFor) out.push('--forwarded-for', peer.forwardedFor);
  return out;
}

export const NOT_OWNER = { ok: false, error: 'Only the owner of this install can manage its devices.' };

export function createDevicesRouter(deps: DevicesDeps = defaultDevicesDeps()): Router {
  const router = Router();

  function owner(req: Request, res: Response): Principal | null {
    const p = deps.principal(req);
    if (!p) { res.status(401).json({ ok: false, error: 'unauthorized' }); return null; }
    if (!(isUnscopedAdmin(p) && deps.role(req) === 'admin')) { res.status(403).json(NOT_OWNER); return null; }
    return p;
  }

  function send(res: Response, v: Record<string, unknown>): void {
    const { status, ...body } = v;
    res.set('Cache-Control', 'no-store').status(Number(status) || 502).json(body);
  }

  router.get('/', async (req: Request, res: Response) => {
    if (!owner(req, res)) return;
    send(res, await deps.run(['list']));
  });

  router.post('/pair-code', async (req: Request, res: Response) => {
    const p = owner(req, res);
    if (!p) return;
    send(res, await deps.run(['admin-code', ...personArgs(p.username, answerPeer(req))]));
  });

  router.post('/:id/revoke', async (req: Request, res: Response) => {
    const p = owner(req, res);
    if (!p) return;
    const id = String(req.params.id);
    if (!DEVICE_ID.test(id)) { res.status(404).json({ ok: false, error: 'No such device.' }); return; }
    const v = await deps.run(['revoke', '--id', id, ...personArgs(p.username, answerPeer(req))]);
    send(res, v);
    if (Number(v.status) === 200 && v.ok === true) void deps.notifyRevoked(id).catch(() => undefined);
  });

  return router;
}
