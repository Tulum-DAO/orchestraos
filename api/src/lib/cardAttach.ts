/**
 * Card attach, the pure half (card guard v2; services/card-attach.ts runs it). A seat's closing reply to a turn the
 * operator opened can be ABOUT a waiting card without naming its id ("it's on your card"). Instead of refusing that
 * reply (the old Stop hook, hooks/card_reply_guard.py), the server decides once which single waiting card the reply is
 * about and rides it on the reply's `cards` (transcript.v2, lib/turnCards.ts second source), so the chat shows the
 * card answerable under the reply.
 *
 * This file holds the rules, pure so they are tested without a store or a model:
 *  - which ids a text already names (a full id, or a short id apr_<8 hex> that names the card it starts);
 *  - the words ranking over waiting cards (the port of scripts/approval.py `_rank_by_words`: title 3, feature 2,
 *    summary / task / blocks 1, word starts only, stop words out; for a reply's words also REPLY_STOP);
 *  - the candidate set (the seat's own waiting cards UNION the words ranking's top 5, at most MAX_CANDIDATES);
 *  - the model's prompt and the strict reading of its answer: ONE id from the candidates, confidence at least
 *    MIN_CONFIDENCE, or nothing.
 */

export const FULL_ID = /\b(?:apr|qnr)_[0-9a-f]{8}_\d{1,8}\b/g;
/** A short id: the prefix and 8 hex digits with no _<digits> tail (web and iOS draw it as the card's chip). */
export const SHORT_ID = /\b(?:apr|qnr)_[0-9a-f]{8}\b(?!_\d)/g;
/** The id of a card's short form: apr_ + 8 hex. */
export const shortOf = (id: string): string => String(id).slice(0, 12);

/** A reply that ends on one of these is a quiet or acknowledge turn (hooks/card_reply_guard.py QUIET_MARKERS). */
export const QUIET_MARKERS = ['⤷ quiet', '⤷ continuing'];
/** Attach only at this confidence or above. */
export const MIN_CONFIDENCE = 0.8;
/** Cards shown to the model, at most. */
export const MAX_CANDIDATES = 8;
/** The words ranking's share of the candidates. */
export const RANK_LIMIT = 5;

export interface Named { full: Set<string>; short: Set<string> }

/** The card ids a text names: full ids, and short ids (each names the card it starts). */
export function namedIds(text: string): Named {
  const s = String(text ?? '');
  return { full: new Set(s.match(FULL_ID) ?? []), short: new Set(s.match(SHORT_ID) ?? []) };
}

/** Whether the text (its namedIds) already names this card: its full id, or its short form. */
export function namesCard(id: string, named: Named): boolean {
  return named.full.has(id) || named.short.has(shortOf(id));
}

/** Short ids the text names without their full id beside them. */
export function bareShortIds(text: string): string[] {
  const n = namedIds(text);
  const fullShorts = new Set([...n.full].map(shortOf));
  return [...n.short].filter((s) => !fullShorts.has(s)).sort();
}

export function quietReply(text: string): boolean {
  const lines = String(text ?? '').trim().split('\n').map((l) => l.trim()).filter(Boolean);
  return lines.length > 0 && QUIET_MARKERS.includes(lines[lines.length - 1]);
}

/** A waiting card or questionnaire, as the candidate search reads it. */
export interface PendingCard {
  id: string;
  from_agent: string;
  title: string;
  feature?: string | null;
  summary?: string | null;
  /** block_task + blocks_what, joined (approval rows only). */
  rest?: string | null;
  created_at?: string | null;
}

const RANK_STOP = new Set(('the a an and or of to for on in at is it its this that with from card cards about any '
  + 'what which my your his').split(' '));
/** More stop words for a REPLY's words (a reply is long, a search topic is not): the status words the fleet puts at the
 *  front of card titles ("Done: ...", "still open: ...", "Overdue: ...") and everyday verbs, which otherwise rank every
 *  such card above the one the reply is about (measured on 2027-01-01 replies: the bizypro sign-in card fell out of the
 *  top 5 behind four "Done:" / "still open:" rows). */
export const REPLY_STOP = new Set(('done still open overdue owes you are was were been have has had not but can will would '
  + 'now new one two all get got just also then than there here into out our they them their she her him who how when '
  + 'why yes no ok okay tomorrow today tonight').split(' '));

const escapeRe = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/** scripts/approval.py `_rank_by_words`: cards ranked by how many of the topic's words they carry (title 3, feature 2,
 *  summary / task / blocks 1; a word counts at a word start: "art" is not "part"). Cards with no word are dropped; ties
 *  keep the input order. At most `limit`. */
export function rankByWords(rows: PendingCard[], topic: string, limit = RANK_LIMIT, stop: Set<string> = new Set()): PendingCard[] {
  const words = [...new Set((String(topic ?? '').toLowerCase().match(/[a-z0-9]+/g) ?? [])
    .filter((w) => w.length > 2 && !RANK_STOP.has(w) && !stop.has(w)))];
  if (!words.length) return [];
  const res = words.map((w) => new RegExp(`\\b${escapeRe(w)}`));
  const scored: { score: number; i: number; r: PendingCard }[] = [];
  rows.forEach((r, i) => {
    const title = String(r.title ?? '').toLowerCase();
    const feature = String(r.feature ?? '').toLowerCase();
    const rest = `${r.summary ?? ''} ${r.rest ?? ''}`.toLowerCase();
    let score = 0;
    for (const re of res) score += 3 * +re.test(title) + 2 * +re.test(feature) + +re.test(rest);
    if (score) scored.push({ score, i, r });
  });
  return scored.sort((a, b) => b.score - a.score || a.i - b.i).slice(0, limit).map((s) => s.r);
}

export function canonAuthor(name: string): string {
  return String(name || '').replace(/-(?:gen|g)\d+$/, '');
}

/** The cards the model chooses among: the words ranking's top RANK_LIMIT over every waiting card (for the operator's
 *  message and the reply), then the seat's own waiting cards newest first, no id twice, at most MAX_CANDIDATES.
 *  `pending` is newest first. */
export function candidatesFor(pending: PendingCard[], agent: string, operatorText: string, replyText: string): PendingCard[] {
  const me = canonAuthor(agent);
  // (the caller has already dropped cards outside the seat's client scope and cards whose text carries a secret)
  const ranked = rankByWords(pending, `${operatorText}\n${replyText}`, RANK_LIMIT, REPLY_STOP);
  const mine = pending.filter((p) => canonAuthor(p.from_agent) === me);
  const out: PendingCard[] = [];
  const seen = new Set<string>();
  for (const p of [...ranked, ...mine]) {
    if (seen.has(p.id)) continue;
    seen.add(p.id);
    out.push(p);
    if (out.length >= MAX_CANDIDATES) break;
  }
  return out;
}

const one = (s: unknown, n: number) => String(s ?? '').replace(/\s+/g, ' ').trim().slice(0, n);
/** Card text as the model may see it: every link replaced by <link> (seats put sign-in links in card text on purpose,
 *  and a link can carry a token), then cut to n chars. */
const cardText = (s: unknown, n: number) => one(String(s ?? '').replace(/\b(?:https?|wss?|file):\/\/\S+|\bwww\.\S+/gi, '<link>'), n);

export const ATTACH_SYSTEM = `You decide which ONE waiting card an AI agent's reply to the operator is about, so his chat can show that card, answerable, under the reply.

A card is a decision or approval waiting on the operator (listed below with its id, title and summary).

Pick a card only when the reply is clearly about THAT card's decision: it points him at it ("it's on your card", "approve it when you can", "the card is waiting"), or it discusses the very thing the card asks him to decide, in answer to his message.

The card must match the specifics the reply discusses: a card about another build number, version, person, amount or account is a different card, however close its topic.

Answer null when:
- the reply talks about cards in general, the card UI, a tray, a list or counts of cards ("the tray shows one row per person", "cards waiting 120 now"), or any other kind of card;
- the reply says a card is still TO COME ("you'll get a card when it's done", "the install card will ask", "next, an install card") and points at no listed card that is waiting now;
- the reply is about something no listed card asks;
- two or more cards fit about equally;
- you are unsure.

Answer with JSON only: {"id": "<an id from the list>" or null, "confidence": 0.0-1.0, "why": "<at most 12 words>"}`;

export function attachUserText(operatorText: string, replyText: string, cands: PendingCard[]): string {
  const list = cands.map((c) => `- ${c.id} | ${cardText(c.title, 160)}${c.summary ? ` | ${cardText(c.summary, 200)}` : ''}`).join('\n');
  return `The operator's message:\n${String(operatorText ?? '').slice(0, 1200)}\n\nThe agent's reply:\n${String(replyText ?? '').slice(0, 2500)}\n\nWaiting cards:\n${list}`;
}

export interface AttachAnswer { id: string | null; confidence: number; why: string; ids: number }

/** The model's JSON, strictly: `id` a string or null, `confidence` a number. `ids` counts the card ids the id field
 *  holds (two in one string, or an array, is two). Null when it is not the shape. */
export function parseAttach(raw: string): AttachAnswer | null {
  let o: any;
  try { o = JSON.parse(raw); } catch {
    const m = /\{[\s\S]*\}/.exec(String(raw ?? ''));
    if (!m) return null;
    try { o = JSON.parse(m[0]); } catch { return null; }
  }
  if (!o || typeof o !== 'object' || Array.isArray(o) || !('id' in o)) return null;
  const c = Number(o.confidence);
  if (o.confidence === undefined || o.confidence === null || !Number.isFinite(c)) return null;
  const why = one(o.why, 200);
  const confidence = Math.max(0, Math.min(1, c));
  if (o.id === null || (typeof o.id === 'string' && /^(null|none|n\/a)?$/i.test(o.id.trim()))) {
    return { id: null, confidence, why, ids: 0 };
  }
  if (Array.isArray(o.id)) return { id: null, confidence, why, ids: o.id.length };
  if (typeof o.id !== 'string') return null;
  const found = o.id.match(FULL_ID) ?? [];
  return { id: found.length === 1 ? found[0] : (found.length ? null : o.id.trim()), confidence, why, ids: found.length };
}

/** What the answer attaches: exactly one id, in the candidate set, at MIN_CONFIDENCE or above. `reason` names the
 *  outcome for the audit (attach, model-null, two-ids, not-a-candidate, weak). */
export function judge(a: AttachAnswer, candidateIds: Set<string>): { card: string | null; reason: string } {
  if (a.ids > 1) return { card: null, reason: 'two-ids' };
  if (!a.id) return { card: null, reason: 'model-null' };
  if (!candidateIds.has(a.id)) return { card: null, reason: 'not-a-candidate' };
  if (a.confidence < MIN_CONFIDENCE) return { card: null, reason: 'weak' };
  return { card: a.id, reason: 'attach' };
}
