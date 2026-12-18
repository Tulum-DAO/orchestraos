/**
 * arturoHost.ts — Arturo used from INSIDE another app (`hostApp`): today the spending tracker, which embeds Arturo's
 * button and pane as a widget (spending-tracker vendor/arturo-widget). The widget runs the dashboard's own components
 * on a memory route, so the route the pane knows is the widget's, not the page the operator is on. The host page
 * tells the widget which of its pages is open and what that page shows; the widget publishes it here, and every
 * context the pane sends carries it:
 *
 *   text turn   context {route: <host route>, widgetRoute: <the pane's route>, app, page: {title, summary}, ...}
 *   relay call  hello / {event:"context"} frames gain {app, page: {title, summary}} (route = the host route)
 *   native call {type:"context", app, host: {route, title, summary}}
 *
 * Nothing is published in the dashboard itself, so there every function here is a no-op.
 * The server bounds all of it again (api/src/routes/arturo.ts pickPage, services/arturo/host_page.py) and gives the
 * summary to the brain as untrusted page data.
 */
import type { ArturoContext } from './arturo.ts';

export interface HostPage { app: string; route: string; title?: string; summary?: string }

export const HOST_APP_RE = /^[a-z0-9][a-z0-9-]{0,39}$/;
export const HOST_ROUTE_MAX = 200;
export const HOST_TITLE_MAX = 120;
export const HOST_SUMMARY_MAX = 1500;

function clipLine(v: unknown, n: number): string | undefined {
  if (typeof v !== 'string') return undefined;
  const t = v.replace(/\s+/g, ' ').trim();
  if (!t) return undefined;
  return t.length > n ? `${t.slice(0, n - 1).trimEnd()}…` : t;
}

function clipText(v: unknown, n: number): string | undefined {
  if (typeof v !== 'string') return undefined;
  const t = v.split('\n').map((l) => l.replace(/\s+/g, ' ').trim()).filter(Boolean).slice(0, 40).join('\n');
  if (!t) return undefined;
  return t.length > n ? `${t.slice(0, n - 1).trimEnd()}…` : t;
}

/** A host page as the host posted it, validated and bounded, or null (not a page record). */
export function pickHostPage(raw: unknown): HostPage | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const r = raw as Record<string, unknown>;
  if (typeof r.app !== 'string' || !HOST_APP_RE.test(r.app)) return null;
  const route = clipLine(r.route, HOST_ROUTE_MAX);
  if (!route || !route.startsWith('/')) return null;
  const out: HostPage = { app: r.app, route };
  const title = clipLine(r.title, HOST_TITLE_MAX);
  const summary = clipText(r.summary, HOST_SUMMARY_MAX);
  if (title) out.title = title;
  if (summary) out.summary = summary;
  return out;
}

// ---- the one host page of this window ----------------------------------------------------------------------------
let _host: HostPage | null = null;
const _subs = new Set<() => void>();

const same = (a: HostPage | null, b: HostPage | null) =>
  a === b || (!!a && !!b && a.app === b.app && a.route === b.route && a.title === b.title && a.summary === b.summary);

/** The host app's page changed (null: no host app). Returns whether it was taken. */
export function setArturoHost(raw: unknown): boolean {
  const next = raw === null ? null : pickHostPage(raw);
  if (raw !== null && !next) return false;
  if (same(_host, next)) return true;
  _host = next;
  _subs.forEach((fn) => { try { fn(); } catch { /* a bad subscriber must not break the others */ } });
  return true;
}
export function getArturoHost(): HostPage | null { return _host; }
export function subscribeArturoHost(fn: () => void): () => void {
  _subs.add(fn);
  return () => { _subs.delete(fn); };
}

/** A text turn's context with the host page in it, or the context unchanged (no host, or no context: the operator
 *  deleted the page-context card, which drops the host page too). */
export function withHost(ctx: ArturoContext | null, host: HostPage | null = _host): ArturoContext | null {
  if (!ctx || !host) return ctx;
  const page: { title?: string; summary?: string } = {};
  if (host.title) page.title = host.title;
  if (host.summary) page.summary = host.summary;
  return { ...ctx, route: host.route, widgetRoute: ctx.route, app: host.app, ...(Object.keys(page).length ? { page } : {}) };
}

/** The relay call frame's extra fields ({app, page}); {} without a host. */
export function hostCallFields(host: HostPage | null | undefined): { app?: string; page?: { title?: string; summary?: string } } {
  if (!host) return {};
  const page: { title?: string; summary?: string } = {};
  if (host.title) page.title = host.title;
  if (host.summary) page.summary = host.summary;
  return { app: host.app, page };
}

/** The label of the pane's page-context card for a host page ("Spending · Activity"), or null. */
export function hostCardLabel(host: HostPage | null | undefined): string | null {
  return host?.title || null;
}
