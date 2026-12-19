/**
 * Who is calling this API — one place, fail-closed.
 *
 * The vulnerability this replaces (2026-09-29, proven exploitable live): every route
 * derived identity inline as `req.headers['x-orchestra-user'] || operatorId`, with
 * `role || 'admin'` and `allowed-agents || '*'`. So an unauthenticated request header
 * granted admin with wildcard agent scope, and agent-send used the same header as the
 * msg_store from_agent — letting any local caller issue instructions attributed to gm.
 *
 * THIS MODULE IS NOT AUTHENTICATION. It cannot be: nothing in this repo authenticates
 * anyone. The headers were designed to be set by a trusted reverse proxy ("combo-proxy")
 * that is not present here — verified by grep, nothing sets them. So:
 *
 *   * DEFAULT (no proxy, today): identity headers are IGNORED ENTIRELY. Every caller is
 *     the configured operator. Spoofing becomes impossible rather than merely harder —
 *     `X-Orchestra-User: eve` has no effect at all — and the dashboard, which sends no
 *     headers, behaves exactly as before.
 *   * TRUSTED (ORCHESTRA_API_TRUST_IDENTITY_HEADERS=1, only correct when a proxy that
 *     authenticates and OVERWRITES these headers sits in front): headers are honoured and
 *     fail closed — absent role means no role, absent scope means empty scope, absent
 *     identity means no principal (callers must 401).
 *
 * The residual, which is a real limitation and not covered here: with the API bound to
 * loopback, anything running on this machine is the operator. Closing that needs a real
 * authenticated principal (a token the API verifies, or a proxy it can trust), which is a
 * design change, not a patch.
 */
import type { Request } from 'express';
import { loadConfig } from './config.js';
import { isLoopback, tailscaleRole, tailscaleUsers, type InstallRole, type TailscaleUser } from './tailscale-identity.js';
import { comboProxyAdmin } from './combo-vouch.js';
export type { InstallRole };

export interface Principal {
  username: string;
  role: string;
  /** '*' means every agent; an array is an explicit allowlist; [] means none. */
  allowedAgents: string | string[];
  clientScope: string | null;
  /** false when the identity was assumed from config rather than asserted by a proxy. */
  trusted: boolean;
}

/** Only true when an authenticating proxy is declared to be in front of this API. */
export function trustsIdentityHeaders(): boolean {
  const v = (process.env.ORCHESTRA_API_TRUST_IDENTITY_HEADERS || '').trim().toLowerCase();
  return v === '1' || v === 'true' || v === 'yes' || v === 'on';
}

function header(req: Request, name: string): string {
  const v = req.headers[name];
  return (Array.isArray(v) ? v[0] : v || '').toString().trim();
}

/**
 * The calling principal, or null when identity is required but absent.
 * null NEVER means "admin" — callers must treat it as 401.
 */
export function principal(req: Request): Principal | null {
  if (!trustsIdentityHeaders()) {
    // No proxy to vouch for anyone: ignore what the client claims and use the configured
    // operator. This is the line that makes the reported exploit inert.
    return {
      username: loadConfig().operatorId,
      role: 'admin',
      allowedAgents: '*',
      clientScope: null,
      trusted: false,
    };
  }

  const username = header(req, 'x-orchestra-user');
  if (!username) return null;                       // fail closed: no identity, no access

  const role = header(req, 'x-orchestra-role');     // NO 'admin' default
  const clientScope = header(req, 'x-orchestra-client') || null;
  const allowedRaw = header(req, 'x-orchestra-allowed-agents');

  let allowedAgents: string | string[] = [];        // NO '*' default
  if (clientScope) {
    allowedAgents = clientScope;                    // tag-based: API filters by client tag
  } else if (allowedRaw === '*') {
    allowedAgents = '*';
  } else if (allowedRaw) {
    try {
      const parsed = JSON.parse(allowedRaw);
      allowedAgents = Array.isArray(parsed) ? parsed : allowedRaw.split(',').map(s => s.trim());
    } catch {
      allowedAgents = allowedRaw.split(',').map(s => s.trim()).filter(Boolean);
    }
  }

  return { username, role, allowedAgents, clientScope, trusted: true };
}

/** Tenant scoping, fail-closed: a caller with no role is never an admin. */
export function tenantScope(req: Request): { isAdmin: boolean; clientScope: string | null } {
  const p = principal(req);
  if (!p) return { isAdmin: false, clientScope: null };
  return { isAdmin: p.role === 'admin', clientScope: p.role === 'admin' ? null : p.clientScope };
}

/**
 * The agent id a write should be attributed to. NEVER a raw client header — that is what
 * allowed instructions to be posted as gm. Untrusted mode always yields the configured
 * operator; trusted mode yields the proxy-asserted principal.
 */
export function actingAgent(req: Request): string | null {
  const p = principal(req);
  return p ? p.username : null;
}

/** The Tailscale login Serve stamped on this request, only when it came through the local proxy (loopback). */
export function tailscaleLogin(req: Request): string | null {
  if (!isLoopback(req.socket?.remoteAddress)) return null;
  return header(req, 'tailscale-user-login').toLowerCase() || null;
}

/**
 * The caller's role on this INSTALL (Settings: Everyone rows are admin-only). Separate from `role` above, which
 * drives tenant scoping: a member must keep seeing every agent, only the install-wide settings are locked.
 *   trusted proxy  -> its asserted role ('admin' or not; absent is never admin)
 *   combo-proxy    -> a verified vouch (secret, loopback) whose combo role is admin: with a tailnet login stamped,
 *                     that login's role in tailscale-users; with none (the public hostname), admin
 *   otherwise      -> the Tailscale login's role in tailscale-users (a listed login with no role = admin); a login
 *                     not in the file, or a request with no login at all, is a member ("Always
 *                     member"). No exception for local callers: nothing in this repo calls an admin-gated route
 *                     (PUT /api/settings/*, PUT /api/agents/:id/takes-calls, PUT /api/arturo/ptt/voice without an
 *                     agent) except the dashboard, which arrives through Serve with a login, or through combo
 *                     (above) on the public hostname, where combo admits only a password session without one.
 */
export function installRole(req: Request, users?: TailscaleUser[]): InstallRole {
  if (trustsIdentityHeaders()) return principal(req)?.role === 'admin' ? 'admin' : 'member';
  const login = tailscaleLogin(req);
  if (login) return tailscaleRole(login, users ?? tailscaleUsers());
  // The combo-proxy path (2026-11-21: the owner read as member there): combo authenticates the tailnet caller and
  // stamps x-orchestra-tailnet-login with its shared secret. Only a request whose secret verifies (lib/combo-vouch.ts,
  // loopback, timing-safe) and whose combo role is admin counts. A stamped tailnet login must then be listed as admin
  // in tailscale-users; with none stamped (the public hostname) see below. A bare or forged header without the secret
  // stays a member.
  if (!comboProxyAdmin(req)) return 'member';
  const comboLogin = header(req, 'x-orchestra-tailnet-login').toLowerCase();
  if (comboLogin) return tailscaleRole(comboLogin, users ?? tailscaleUsers()) === 'admin' ? 'admin' : 'member';
  // The public hostname (Funnel) carries no Tailscale identity at all (2026-12-19: the owner read as member on his
  // phone there, and "Connect Claude" told him to ask an admin). Combo signed him in with his own password session and
  // vouches for it with the shared secret: a verified vouch whose combo role is admin is the owner's word, never a
  // client header (a bare or forged role without the secret stays a member, above).
  return 'admin';
}

/** Who to name in "Changed by …": the Tailscale login when there is one, else the principal. */
export function changedBy(req: Request): string {
  return tailscaleLogin(req) ?? principal(req)?.username ?? 'unknown';
}
