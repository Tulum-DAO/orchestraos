/**
 * One-button Connect on the web feed (contract/notes/connect.md): the API side of the gateway's _connect_row
 * (scripts/watch_gateway.py), mirroring claudeAuthRow. A card of kind 'connect' never carries its raw spec out (the
 * expected account, its domain, the OAuth client NAME), and never anything to tap: it closes itself once connected.
 *
 *   a client that sends X-Client-Capabilities: connect
 *       menu {connect: {provider, name, scopes_words, seat, expires_at, account_masked}, options: []}
 *   any other client
 *       menu {read_only: true, fail_safe: true, options: [], notice}
 *   both: the plain link {url, label} (the ?card= start, which works from a browser on the tailnet signed in as the
 *   owner). link.kind is not served by the API yet (lib/cardLink.ts serves {url, label} only).
 *
 * The spec is rebuilt from a fixed list. The rows from approval.py pending --json already carry the masked form;
 * the routes that read the ledger directly (the chat's /decisions, a card opened by reference) carry the raw spec,
 * whose account is masked here.
 */
import type { Request } from 'express';
import type { CardLink } from './cardLink.js';

export const CONNECT_NOTICE = 'Connect: open the link on a device on your tailnet, or update the app.';
const SPEC_KEYS = ['provider', 'name', 'scopes_words', 'seat', 'expires_at'] as const;

export function clientConnects(req: Request | null | undefined): boolean {
  const cap = (req?.headers?.['x-client-capabilities'] as string) || '';
  return cap.split(/[,\s]+/).map((t) => t.trim().toLowerCase()).includes('connect');
}

/** r•••@example.com (scripts/connect_card.py mask_account). */
export function maskAccount(email: unknown): string | null {
  if (typeof email !== 'string' || !email.includes('@')) return null;
  const at = email.indexOf('@');
  return (email.slice(0, 1) || '?') + '•••' + email.slice(at);
}

function parsed(menu: unknown): Record<string, unknown> | null {
  if (typeof menu === 'string') {
    try { menu = JSON.parse(menu); } catch { return null; }
  }
  return menu && typeof menu === 'object' && !Array.isArray(menu) ? menu as Record<string, unknown> : null;
}

/** The served menu.connect, or null when the row carries no well-formed spec. */
export function connectSpec(menu: unknown): Record<string, string | null> | null {
  const spec = parsed(parsed(menu)?.connect);
  if (!spec) return null;
  const out: Record<string, string | null> = {};
  for (const k of SPEC_KEYS) {
    if (typeof spec[k] !== 'string') return null;
    out[k] = spec[k] as string;
  }
  out.account_masked = typeof spec.account_masked === 'string' ? spec.account_masked : maskAccount(spec.account);
  return out;
}

/** The row as a client may see it; any row that is not a connect card passes through untouched. */
export function connectRow<T extends { kind?: unknown; menu?: unknown; options?: unknown; link?: unknown }>(
  r: T, capable: boolean): T {
  if (!r || r.kind !== 'connect') return r;
  const spec = connectSpec(r.menu);
  const raw = r.link && typeof r.link === 'object' ? r.link as CardLink : null;
  const menu: Record<string, unknown> = capable && spec
    ? { connect: spec, options: [] }
    : { read_only: true, fail_safe: true, options: [], notice: CONNECT_NOTICE };
  const link: CardLink | null = spec && raw ? { url: raw.url, label: raw.label } : null;
  return { ...r, options: [], menu, ...('link' in r || link ? { link } : {}) } as T;
}
