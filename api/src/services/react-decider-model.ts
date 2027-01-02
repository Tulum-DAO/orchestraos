/**
 * The react decider's model call (services/react-decider.ts). Measured 2026-12-09 on 50 of the operator's real
 * messages (p50 / p95 / max, seconds): gemini-2.5-flash-lite 0.37 / 0.54 / 0.64, gemini-3.5-flash-lite 0.52 / 0.66 /
 * 0.79, gpt-4.1-mini 0.72 / 0.88 / 2.39, gpt-5.4-nano 0.75 / 1.04 / 2.23, gpt-4o-mini 0.65 / 1.42 / 2.16. The Gemini
 * models put a joke on a frustrated all-caps order (😂/💀 on "NO NOT RUNDAY"); gpt-4.1-mini read those right (🫡), so it
 * is the primary and gemini-3.5-flash-lite is hedged in when it has not answered in HEDGE_MS. First valid answer wins.
 * Keys are read by reference from <data dir>/.env.secrets at call time, never logged. The hedged call itself
 * (hedgedJson) is shared with the card attach decider (services/card-attach.ts), which reads its token counts.
 */
import { readFileSync } from 'fs';
import { join } from 'path';
import type { Decide, DecideInput, Decision, Intent } from './react-decider.js';

const PRIMARY = 'gpt-4.1-mini';
const HEDGE = 'gemini-3.5-flash-lite';
const HEDGE_MS = 900;
const TIMEOUT_MS = 4000;
const INTENTS = new Set<Intent>(['ack', 'work', 'celebrate', 'laugh', 'agree', 'empathy', 'question', 'none']);

/** Each seat's voice in its reactions (gm: gm crisp, Arturo warm, builders nerdy). */
export function personality(agent: string): string {
  const a = agent.toLowerCase();
  if (a === 'gm' || a.startsWith('gm-')) return 'crisp, decisive chief of staff';
  if (a.includes('arturo')) return 'warm, upbeat voice assistant';
  if (/(builder|dev|eng|code)/.test(a)) return 'nerdy, sharp engineer';
  if (a.startsWith('pm-')) return 'organised, reliable project manager';
  return 'capable, friendly teammate';
}

export function systemPrompt(i: DecideInput): string {
  const head = `You pick ONE emoji reaction that an AI teammate puts on the operator's chat message, the way a sharp human colleague taps a reaction in iMessage or Slack, and the way Grok Bot and Muse do. It lands within a second, before any text reply, so it must read the message right.

Who reacts: ${i.agent} (${personality(i.agent)}).
`;
  const palette = `- 🔥 or 🎉 he shares a win, great news or a milestone ("it worked!", "we closed the deal")
- 🙏 or ❤️ he thanks the agent, or says something kind or personal
- 👍 or ✅ a bare "ok", "approved", "go", "sounds good" that needs no words back
- 😂 or 💀 a joke or banter ("lol", irony), never on anything serious
- 🫡 or 👀 a BIG new ask that starts a project or a long hunt ("spin up a new agent for X and research Y"), so he knows
  it was taken on before any words come back. An ordinary instruction ("fix it", "remove the table", "try again",
  "rebuild it") is NOT a big ask: null.`;
  if (i.reply !== undefined) {
    return `${head}
The agent first reacted ${i.current} to his message, and has now finished its turn. Decide whether to swap that reaction for one that says how it went, from his message and the first line of the agent's reply:
- ✅ done as asked; 🚀 shipped or live; 🎯 exactly what he wanted; 🔥 a big win; 🎉 a milestone; 💯 fully agreed
Keep ${i.current} (answer null) when the work is not finished, the reply asks him something, reports a problem, or is only an acknowledgment.

Answer with JSON only: {"emoji": "<one emoji>" or null, "intent": "celebrate" or "none", "confidence": 0.0-1.0}`;
  }
  return `${head}
Most messages get NO reaction: answer null. The agent replies in words, and an emoji on every message is noise he has
asked to stop. React only when the emoji says something the words will not, about one message in four or fewer:
${palette}

Answer null for: any question, a status ask ("where are we", "is X done"), an instruction or a correction the agent will
act on and answer in words, a complaint ("it's not actually doing it"), anything angry, frustrated, serious or upset, a
long paste, a report or a screenshot, and any doubt. No emoji outside the list above.
Never use the emoji he saw last (${i.lastEmoji ?? 'none'}).

Recent messages from him for tone (oldest first), not to react to:
${i.recent.length ? i.recent.map((m) => '- ' + m.slice(0, 200)).join('\n') : '- (none)'}

Answer with JSON only: {"emoji": "<one emoji>" or null, "intent": one of "ack","work","celebrate","laugh","agree","empathy","question","none", "confidence": 0.0-1.0}`;
}

export function userText(i: DecideInput): string {
  return i.reply !== undefined ? `His message: ${i.text.slice(0, 1200)}\n\nThe agent's reply, first line: ${i.reply.slice(0, 300)}`
    : i.text.slice(0, 1500);
}

/** The model's JSON as a decision; "null"/"none"/"" are no reaction. Null when it is not the shape. */
export function parseDecision(raw: string, model: string, ms: number): Decision | null {
  let o: any;
  try { o = JSON.parse(raw); } catch {
    const m = /\{[\s\S]*\}/.exec(raw);
    if (!m) return null;
    try { o = JSON.parse(m[0]); } catch { return null; }
  }
  if (!o || typeof o !== 'object') return null;
  let emoji = typeof o.emoji === 'string' ? o.emoji.trim() : null;
  if (emoji && /^(null|none|n\/a)?$/i.test(emoji)) emoji = null;
  const intent: Intent = INTENTS.has(o.intent) ? o.intent : 'none';
  const c = Number(o.confidence);
  return { emoji: emoji || null, intent, confidence: Number.isFinite(c) ? Math.max(0, Math.min(1, c)) : 0, model, ms };
}

let keyCache: { at: number; keys: Record<string, string> } | null = null;
function keys(orch: string): Record<string, string> {
  if (keyCache && Date.now() - keyCache.at < 60_000) return keyCache.keys;
  const out: Record<string, string> = {};
  try {
    for (const line of readFileSync(join(orch, '.env.secrets'), 'utf-8').split('\n')) {
      const m = /^\s*(?:export\s+)?(OPENAI_API_KEY|GEMINI_API_KEY)\s*=\s*(.*)$/.exec(line);
      if (m) out[m[1]] = m[2].trim().replace(/^['"]|['"]$/g, '');
    }
  } catch { /* no keys: no decisions */ }
  keyCache = { at: Date.now(), keys: out };
  return out;
}

type Fetch = typeof fetch;

/** One JSON-only model call: the system and user text, the answer's token budget and temperature. */
export interface JsonPrompt { system: string; user: string; maxTokens: number; temperature: number }
/** A model's raw text with the call's token counts as the API reported them (null: not reported). */
interface RawAnswer { text: string; tokensIn: number | null; tokensOut: number | null }
/** The first valid answer of a hedged call: the accepted value, the model that gave it, the latency and its tokens. */
export interface HedgedAnswer<T> { value: T; model: string; ms: number; tokensIn: number | null; tokensOut: number | null }

const count = (n: unknown): number | null => (typeof n === 'number' && Number.isFinite(n) ? n : null);

async function callOpenAI(f: Fetch, key: string, p: JsonPrompt, signal: AbortSignal): Promise<RawAnswer> {
  const r = await f('https://api.openai.com/v1/chat/completions', {
    method: 'POST', signal,
    headers: { Authorization: `Bearer ${key}`, 'content-type': 'application/json' },
    body: JSON.stringify({ model: PRIMARY, temperature: p.temperature, max_tokens: p.maxTokens, response_format: { type: 'json_object' },
      messages: [{ role: 'system', content: p.system }, { role: 'user', content: p.user }] }),
  });
  if (!r.ok) throw new Error(`openai ${r.status}`);
  const d: any = await r.json();
  return { text: String(d?.choices?.[0]?.message?.content ?? ''),
    tokensIn: count(d?.usage?.prompt_tokens), tokensOut: count(d?.usage?.completion_tokens) };
}

async function callGemini(f: Fetch, key: string, p: JsonPrompt, signal: AbortSignal, model = HEDGE,
                          thinking = 'minimal'): Promise<RawAnswer> {
  const r = await f(`https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent`, {
    method: 'POST', signal,
    headers: { 'x-goog-api-key': key, 'content-type': 'application/json' },
    body: JSON.stringify({ systemInstruction: { parts: [{ text: p.system }] },
      contents: [{ role: 'user', parts: [{ text: p.user }] }],
      generationConfig: { responseMimeType: 'application/json', temperature: p.temperature, maxOutputTokens: p.maxTokens,
        thinkingConfig: { thinkingLevel: thinking } } }),
  });
  if (!r.ok) throw new Error(`gemini ${r.status}`);
  const d: any = await r.json();
  return { text: String(d?.candidates?.[0]?.content?.parts?.[0]?.text ?? ''),
    // thinking is billed as output: counted in (review #1083 r1), 0 or absent at the react decider's minimal level
    tokensIn: count(d?.usageMetadata?.promptTokenCount),
    // a thinking loop cut at the cap reports thoughts with no candidates count: those tokens are still billed (r2)
    tokensOut: count(d?.usageMetadata?.candidatesTokenCount) === null && count(d?.usageMetadata?.thoughtsTokenCount) === null ? null
      : (count(d?.usageMetadata?.candidatesTokenCount) ?? 0) + (count(d?.usageMetadata?.thoughtsTokenCount) ?? 0) };
}

/** The hedged call, shared by the react decider and the card attach decider (services/card-attach.ts): the primary at
 *  once, the hedge after hedgeMs (or at once when the primary fails), the first answer `accept` takes wins, nothing
 *  after timeoutMs. Null when neither answers. Keys by reference from <orch>/.env.secrets, never logged. */
export function hedgedJson<T>(orch: string, p: JsonPrompt, accept: (raw: string, model: string, ms: number) => T | null,
                              f: Fetch = fetch, hedgeMs = HEDGE_MS, timeoutMs = TIMEOUT_MS): Promise<HedgedAnswer<T> | null> {
  return new Promise<HedgedAnswer<T> | null>((resolve) => {
    const k = keys(orch);
    const ctl = new AbortController();
    const t0 = Date.now();
    let settled = false, pending = 0, hedged = false;
    const finish = (d: HedgedAnswer<T> | null) => { if (settled) return; settled = true; clearTimeout(timer); clearTimeout(hedgeTimer); ctl.abort(); resolve(d); };
    const run = (model: string, call: () => Promise<RawAnswer>) => {
      pending++;
      call().then((raw) => {
        const ms = Date.now() - t0;
        const value = accept(raw.text, model, ms);
        if (value !== null) finish({ value, model, ms, tokensIn: raw.tokensIn, tokensOut: raw.tokensOut });
        else throw new Error('bad shape');
      })
        .catch(() => { if (model === PRIMARY) startHedge(); })
        .finally(() => { pending--; if (!pending && hedged) finish(null); });
    };
    const startHedge = () => {
      if (hedged || settled) return;
      hedged = true;
      if (k.GEMINI_API_KEY) run(HEDGE, () => callGemini(f, k.GEMINI_API_KEY, p, ctl.signal));
    };
    const timer = setTimeout(() => finish(null), timeoutMs);
    const hedgeTimer = setTimeout(startHedge, hedgeMs);
    if (k.OPENAI_API_KEY) run(PRIMARY, () => callOpenAI(f, k.OPENAI_API_KEY, p, ctl.signal));
    else startHedge();
    if (!k.OPENAI_API_KEY && !k.GEMINI_API_KEY) finish(null);
  });
}

/** The hedged decider: the primary at once, the hedge after HEDGE_MS (or at once when the primary fails), first valid
 *  answer wins, nothing after TIMEOUT_MS. Null when neither answers. */
export function modelDecider(orch: string, f: Fetch = fetch, hedgeMs = HEDGE_MS, timeoutMs = TIMEOUT_MS): Decide {
  return (i) => hedgedJson(orch, { system: systemPrompt(i), user: userText(i), maxTokens: 60, temperature: 0.4 },
    (raw, model, ms) => parseDecision(raw, model, ms), f, hedgeMs, timeoutMs).then((a) => a?.value ?? null);
}

/** ONE named Gemini model, no hedge: the card attach's second judge for another seat's card (services/card-attach.ts,
 *  gm msg_894eddfe: flash-lite read shared words as a shared subject). Null on no key, an error, a timeout or an answer
 *  `accept` refuses. Keys by reference from <orch>/.env.secrets, never logged. */
export async function singleJson<T>(orch: string, model: string, p: JsonPrompt, accept: (raw: string, model: string, ms: number) => T | null,
                                    f: Fetch = fetch, timeoutMs = 10_000, thinking = 'low'): Promise<HedgedAnswer<T> | null> {
  const key = keys(orch).GEMINI_API_KEY;
  if (!key) return null;
  const ac = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  // its own timer, not only the abort: a fetch that ignored the signal must not hold the caller (review #1083 r1)
  const late = new Promise<never>((_res, rej) => { timer = setTimeout(() => { ac.abort(); rej(new Error('timeout')); }, timeoutMs); });
  const t0 = Date.now();
  try {
    const raw = await Promise.race([callGemini(f, key, p, ac.signal, model, thinking), late]);
    const ms = Date.now() - t0;
    const value = accept(raw.text, model, ms);
    return value === null ? null : { value, model, ms, tokensIn: raw.tokensIn, tokensOut: raw.tokensOut };
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}
