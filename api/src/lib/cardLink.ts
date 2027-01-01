/**
 * A card's one button {url, label} (contract/notes/card-links-and-secret-forms.md), checked where the API serves it.
 * The same rules as scripts/card_link.py validate(): the Python feed already checks it, but the chat's /decisions and
 * a card opened by reference read the ledger directly, so a hand-written row must fail here too. A link that fails
 * is served as null (never a bad one, and never a reason to blank a list).
 *
 *   https only (http only for localhost, 127.0.0.1, ::1), at most 4096 characters, a plain-ASCII host, no
 *   user:password@ part, no whitespace, control characters or backslash. The label: at most 60 characters on one
 *   line, not a URL; "Open link" when empty.
 */
import { isIP } from 'net';

export interface CardLink { url: string; label: string }

const MAX_URL = 4096;
const MAX_LABEL = 60;
const DEFAULT_LABEL = 'Open link';
const LOCAL_HOSTS = new Set(['localhost', '127.0.0.1', '::1']);
/** Control, invisible format (e.g. a right-to-left override) and line/paragraph separator characters. */
export const CONTROL = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u;
const SPACE = /\s/u;

/** {url, label} as stored and served, or null when it is not a link a card may carry. */
export function servedLink(v: unknown): CardLink | null {
  if (!v || typeof v !== 'object' || Array.isArray(v)) return null;
  const { url: rawUrl, label: rawLabel } = v as Record<string, unknown>;
  if (typeof rawUrl !== 'string') return null;
  const url = rawUrl.trim();
  // lengths in code points, as Python's len() counts them (an emoji is 1, not 2)
  if (!url || [...url].length > MAX_URL || SPACE.test(url) || CONTROL.test(url) || url.includes('\\')) return null;
  const m = /^(https?):\/\/([^/?#]*)/i.exec(url);
  if (!m) return null;
  const scheme = m[1].toLowerCase();
  const authority = m[2];
  // eslint-disable-next-line no-control-regex
  if (!authority || authority.includes('@') || !/^[\x00-\x7f]*$/.test(authority)) return null;
  const hp = /^(?:\[([^\]]*)\]|([^:[\]]+))(?::(\d*))?$/.exec(authority);
  if (!hp) return null;
  // a bracketed host must be a real IPv6 address (Python's urlsplit refuses any other)
  if (hp[1] !== undefined && isIP(hp[1]) !== 6) return null;
  const host = (hp[1] ?? hp[2] ?? '').toLowerCase();
  if (!host || (hp[3] !== undefined && hp[3] !== '' && Number(hp[3]) > 65535)) return null;
  if (scheme === 'http' && !LOCAL_HOSTS.has(host)) return null;
  if (rawLabel != null && typeof rawLabel !== 'string') return null;
  const label = String(rawLabel ?? '').split(/\s+/u).filter(Boolean).join(' ') || DEFAULT_LABEL;
  if ([...label].length > MAX_LABEL || CONTROL.test(label) || label.includes('://')) return null;
  return { url, label };
}

function jsonObject(v: unknown): Record<string, unknown> | null {
  if (typeof v === 'string' && v) {
    try { v = JSON.parse(v); } catch { return null; }
  }
  return v && typeof v === 'object' && !Array.isArray(v) ? v as Record<string, unknown> : null;
}

/** A ledger row's top-level `link`: its evidence.link through servedLink. Null for a secure form (its link is
 *  menu.secret.link) and for a row with none. */
export function rowLink(row: { kind?: unknown; evidence?: unknown }): CardLink | null {
  if (row.kind === 'secret_form') return null;
  const ev = jsonObject(row.evidence);
  return ev ? servedLink(ev.link) : null;
}

/** A parsed evidence object without `link` (it rides out only as the checked top-level `link`); undefined when
 *  nothing else was in it. */
export function evidenceWithoutLink(ev: Record<string, unknown>): Record<string, unknown> | undefined {
  if (!('link' in ev)) return ev;
  const { link: _link, ...rest } = ev;
  return Object.keys(rest).length ? rest : undefined;
}

/** A parsed menu with menu.secret.link checked (dropped when it fails) and menu.secret.digits true only on an otp
 *  form (dropped when it is not a boolean). Any other menu passes through untouched. */
export function cleanSecretMenu(menu: unknown): unknown {
  if (!menu || typeof menu !== 'object' || Array.isArray(menu)) return menu;
  const form = (menu as Record<string, unknown>).secret;
  if (!form || typeof form !== 'object' || Array.isArray(form)) return menu;
  const spec: Record<string, unknown> = { ...(form as Record<string, unknown>) };
  if ('link' in spec) {
    const good = servedLink(spec.link);
    if (good) spec.link = good; else delete spec.link;
  }
  if ('digits' in spec) {
    if (typeof spec.digits === 'boolean') spec.digits = spec.digits && spec.kind === 'otp';
    else delete spec.digits;
  }
  return { ...(menu as Record<string, unknown>), secret: spec };
}
