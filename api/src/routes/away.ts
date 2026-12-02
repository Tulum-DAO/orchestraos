/**
 * The "While you were away" card for the web dashboard (RFC 0002, docs/rfcs/0002-away-card.md).
 *
 *   GET  /api/away?anchor=action|screen[&agent=<id>][&since=<iso>]  -> gateway GET /away (with agent: that agent's
 *        card; with since: what moved since the client's last-presence time). Shaw rule 2 (12-02): the card says
 *        what happened since he last LOOKED, so this adds, for one agent's card, every reply that agent's chat drew
 *        for him since then (replies[]), the links in them (deliverables[]) and a one-line count (in_short). "Nothing
 *        moved" only when no reply, card, link or other item landed.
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
import { redactSecrets } from '../lib/redactSecrets.js';

export interface AwayDeps {
  token: () => string;
  gatewayUrl: () => string;
  fetchJson: (url: string, init: RequestInit, timeoutMs: number) => Promise<{ status: number; body: any }>;
  /** The replies the agent's chat drew for the operator after `sinceMs` (chat-transcript.ts chatRepliesSince). */
  replies: (agentId: string, sinceMs: number) => Promise<{ replies: { ts: string; text: string }[]; partial: boolean }>;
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
    replies: async (agentId, sinceMs) => (await import('./chat-transcript.js')).chatRepliesSince(agentId, sinceMs),
  };
}

const ANCHORS = new Set(['action', 'screen']);
/** An agent id, as the gateway's handle_away accepts it. */
const AGENT_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/;

export const REPLIES_MAX = 20;      // newest first kept; the count says how many there were
export const DELIVERABLES_MAX = 10;
const ONE_LINE = 140;

/** A reply's first line of words, markdown emphasis and link syntax dropped, cut at ONE_LINE. */
export function oneLine(text: string): string {
  const first = text.split('\n').map((l) => l.trim()).find((l) => l && !/^```/.test(l)) ?? '';
  const plain = first.replace(/^(?:#{1,6}\s+|>\s*|[-*]\s+)+/, '').replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/\*\*|__|`/g, '').replace(/\s+/g, ' ').trim();
  return plain.length > ONE_LINE ? `${plain.slice(0, ONE_LINE - 1).trimEnd()}…` : plain;
}

/** The links in the replies, newest reply first, each once: a markdown link keeps its text as the title, a bare URL
 *  is titled by its host and path. */
export function deliverables(replies: { text: string }[]): { title: string; url: string }[] {
  const out: { title: string; url: string }[] = [];
  const seen = new Set<string>();
  const add = (title: string, url: string) => {
    const u = url.replace(/[.,;:!?)\]'"]+$/, '').slice(0, 300);
    if (!/^https?:\/\/[^\s/]+/.test(u) || seen.has(u) || out.length >= DELIVERABLES_MAX) return;
    seen.add(u);
    out.push({ title: (title.trim() || u.replace(/^https?:\/\//, '')).slice(0, 80), url: u });
  };
  for (const r of [...replies].reverse()) {
    const md = [...r.text.matchAll(/\[([^\]]{1,200})\]\((https?:\/\/[^\s)]+)\)/g)];
    for (const m of md) add(m[1], m[2]);
    const rest = r.text.replace(/\[([^\]]{1,200})\]\((https?:\/\/[^\s)]+)\)/g, ' ');
    for (const m of rest.matchAll(/https?:\/\/[^\s<>()`]+/g)) add('', m[0]);
  }
  return out;
}

/** One line counting what landed: replies, cards waiting on you, cards you answered, links, other items. */
export function inShort(n: { replies: number; waiting: number; answered: number; links: number; other: number }): string {
  const bits: string[] = [];
  const say = (k: number, one: string, many: string) => { if (k > 0) bits.push(`${k} ${k === 1 ? one : many}`); };
  say(n.replies, 'reply', 'replies');
  say(n.waiting, 'card waiting on you', 'cards waiting on you');
  say(n.answered, 'card you answered', 'cards you answered');
  say(n.links, 'link', 'links');
  say(n.other, 'other update', 'other updates');
  if (!bits.length) return 'Nothing moved since then.';
  return `Since you last looked: ${bits.length === 1 ? bits[0] : `${bits.slice(0, -1).join(', ')} and ${bits[bits.length - 1]}`}.`;
}

function cut(v: unknown, n: number): string | undefined {
  if (typeof v !== 'string') return undefined;
  const s = v.trim().slice(0, n);
  return s || undefined;
}

export function createAwayRouter(deps: AwayDeps = defaultAwayDeps()): Router {
  const router = Router();

  async function forward(res: any, path: string, init: RequestInit,
                         shape: (body: any) => Promise<any> = async (b) => b) {
    const token = deps.token();
    if (!token) { res.status(502).json({ ok: false, error: 'gateway token unavailable' }); return; }
    let status: number;
    let body: any;
    try {
      ({ status, body } = await deps.fetchJson(`${deps.gatewayUrl()}${path}`, {
        ...init, headers: { ...(init.headers || {}), Authorization: `Bearer ${token}` },
      }, 10000));
    } catch (err: any) {
      res.status(502).json({ ok: false, error: 'gateway unreachable', detail: err?.message });
      return;
    }
    res.status(status).json(status === 200 && body?.ok ? await shape(body) : body);
  }

  /** The gateway's card, plus (Shaw rule 2) one agent's replies since `since` (else since its anchor: your last
   *  action toward it), their links, and the count line; held back like the rest of the card while show is false. */
  async function withReplies(body: any, agent: string | undefined, since: string | undefined): Promise<any> {
    const held = body.show === false;
    let replies: { ts: string; text: string }[] = [];
    let partial = false;
    if (agent && !held) {
      const from = Date.parse(since ?? body.anchor?.at ?? '') || 0;
      try { ({ replies, partial } = await deps.replies(agent, from)); } catch { replies = []; }
      // An agent's words leave the chat here: through the same redactor as the transcript export.
      replies = replies.map((r) => ({ ts: r.ts, text: redactSecrets(r.text).text }));
    }
    const shown = replies.slice(-REPLIES_MAX).reverse().map((r) => ({ ts: r.ts, one_line: oneLine(r.text) }));
    const links = deliverables(replies);
    const cards: any[] = Array.isArray(body.cards) ? body.cards : [];
    const moved: any[] = Array.isArray(body.moved) ? body.moved : [];
    const other = Math.max(0, (Number(body.moved_count) || 0) - moved.filter((m) => m?.kind === 'card').length);
    const out = { ...body, replies: shown, replies_count: replies.length, replies_partial: partial, deliverables: links };
    if (held) return { ...out, in_short: null };
    out.in_short = inShort({ replies: replies.length, waiting: cards.filter((c) => c?.state === 'waiting').length,
      answered: cards.filter((c) => c?.state === 'answered').length, links: links.length, other });
    // The gateway's rules sentence knows nothing of replies: never let it say "Nothing moved" when one landed.
    const quiet = !body.summary?.text || /^Nothing moved\b/.test(String(body.summary.text));
    if (quiet && (replies.length || cards.length || links.length)) {
      out.summary = { ...(body.summary || {}), text: out.in_short, source: 'rules' };
    }
    return out;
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
    // ?since=<iso>: the client's last-presence time (Shaw rule 2); the gateway counts what moved from then.
    const since = req.query.since;
    if (since !== undefined && (typeof since !== 'string' || since.length > 64 || !Number.isFinite(Date.parse(since)))) {
      res.status(400).json({ ok: false, error: 'since must be an ISO 8601 time' }); return;
    }
    const one = typeof agent === 'string' ? `&agent=${encodeURIComponent(agent)}` : '';
    const from = typeof since === 'string' ? `&since=${encodeURIComponent(since)}` : '';
    await forward(res, `/away?anchor=${anchor}${one}${from}`, { method: 'GET' },
      (body) => withReplies(body, typeof agent === 'string' ? agent : undefined, typeof since === 'string' ? since : undefined));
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
