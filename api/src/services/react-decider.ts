/**
 * The react decider (gm msg_ee23246c, the operator's ask 12-08: "help me implement the snappy UX side of things with a
 * decider model"): an agent reacts to the operator's chat message with one emoji within about a second, the way Grok
 * Bot and Muse do, and may swap it when its turn ends (👀 -> ✅).
 *
 * TRIGGER, never in the delivery path: the state hook (hooks/state-event-hook.py) rewrites
 * `state/agent-events/panes/<pane>.json` on every hook event of a Claude seat, with the session id and the CLI's own
 * transcript path. A watch on that directory reads ONLY the lines the transcript gained since the last look, parses
 * them with the chat's own grammar (logParser, stampRefs), and takes each new operator message: a person's user text
 * (openerKind) or a message sent mid-turn (a queued_command line, which has its own uuid and so its own ref). The
 * send itself is untouched: a slow model, a dead key or a throw here never delays or fails a delivery.
 *
 * DECIDER: a fast model (gpt-4.1-mini; gemini-3.5-flash-lite hedged in when it is slow) returns
 * {emoji, intent, confidence}. NO REACTION IS THE DEFAULT (the operator 12-15): most messages get words only, and an
 * emoji lands when it adds meaning (a win he shares, thanks or ok that needs no words, humour, a big new ask). Guards
 * the model cannot override (guard()): nothing on an angry or upset message, nothing below MIN_CONFIDENCE, never the
 * emoji he saw last (the seat's or the fleet's), one reaction per message per agent (the store's own key).
 *
 * LIFECYCLE: the first reaction lands at pickup. When the seat's turn ends (the hook's Stop), a second light pass may
 * swap a "working" reaction (👀 🫡 🤔) for an outcome one (✅ 🚀 🎯 🔥 🎉), from the message and the reply's first
 * line, but only while the reaction is still the decider's own (an agent's `orchestra react` is never overwritten).
 *
 * KILL SWITCH: `state/react-decider.off` (checked on every message). LOG: `logs/react-decider.jsonl`, one row per
 * decision (latency, model, emoji, confidence, guard) and one per operator reaction on an agent message (feedback).
 * No message text is logged.
 */
import { closeSync, existsSync, fstatSync, mkdirSync, openSync, appendFileSync, readFileSync, readSync, statSync, watch,
  rmSync, writeFileSync, type FSWatcher } from 'fs';
import { join, dirname } from 'path';
import { logParser, stripPageContext } from '../routes/chat-transcript.js';
import { stampRefs } from '../lib/messageRef.js';
import { openerKind } from '../lib/audience.js';
import { isEmoji } from '../lib/emoji.js';
import { redactSecrets } from '../lib/redactSecrets.js';
import type { ReactionChange, ReactionKey, StoredReaction } from '../lib/reactions-store.js';

export type Intent = 'ack' | 'work' | 'celebrate' | 'laugh' | 'agree' | 'empathy' | 'question' | 'none';
export interface Decision { emoji: string | null; intent: Intent; confidence: number; model: string; ms: number }
export interface DecideInput { agent: string; text: string; recent: string[]; lastEmoji: string | null;
  reply?: string; current?: string }
export type Decide = (input: DecideInput) => Promise<Decision | null>;

export interface ReactDeciderDeps {
  /** <data dir>: state/agent-events/panes, state/react-decider.off, logs/react-decider.jsonl. */
  orch: string;
  /** The seat that owns a session id, only while that session is the seat's current one. */
  ownerOf: (sid: string) => string | null;
  decide: Decide;
  reactions: {
    list: (surface: 'agent-chat', conv: string) => Record<string, StoredReaction[]>;
    toggle: (key: ReactionKey, emoji: string) => ReactionChange;
  };
  publish: (change: ReactionChange) => void;
  now?: () => number;
  /** Tests: no fs.watch, the caller runs onPaneEvent itself. */
  noWatch?: boolean;
}

/** Working reactions a turn's end may swap; the outcomes it may swap them for. */
const WORKING = new Set(['👀', '🫡', '🤔']);
const OUTCOMES = new Set(['✅', '🚀', '🎯', '🔥', '🎉', '💯']);
const MAX_LINE_BYTES = 4 << 20;
/** On first sight of a transcript, only its last bytes are read (a message is never older than the hook event). */
const FIRST_READ_BYTES = 256 << 10;
/** A message older than this at its pickup is backlog (a restart, a first read): never reacted to. */
const STALE_MS = 120_000;
/** The size check's beat, and how long after its last hook event a transcript stays checked. */
const BEAT_MS = 250;
const ACTIVE_MS = 30 * 60_000;

/** Swearing, exasperation, or shouting with a negative cue: the guard keeps jokes and parties off it whatever the model
 *  says. Shouting alone is not frustration ("THERES OUR SIGNAL BABY" is a win, measured on his own messages). */
export function frustrated(text: string): boolean {
  if (/\b(fuck\w*|wtf|shit\w*|damn|goddamn|ffs|wth|ugh)\b/i.test(text) || /\?{3,}|[?!]{4,}/.test(text)) return true;
  // A repeated correction is serious in any case ("I've told you that you need to ...", 12-15).
  // ['’]: iOS types a curly apostrophe.
  if (/\b(i(?:['’]ve| have)? told you|how many times|you keep\b|i keep (?:telling|saying)|stop (?:doing|using|saying))/i.test(text)) return true;
  const letters = text.replace(/[^A-Za-z]/g, '');
  const upper = letters.replace(/[^A-Z]/g, '').length;
  const shouting = letters.length >= 6 && upper / letters.length >= 0.6;
  return shouting && /\b(no|not|never|why|what|said|stop|again|still|wrong|broken|fix|hate|annoying|wont|won['’]t|doesnt|doesn['’]t|didnt|didn['’]t|cant|can['’]t)\b/i.test(text);
}

/** No reaction is the default (the operator 12-15, reversing 12-08/12-09: "you need to be more intentional with emoji
 *  use, right now you're using it for literally every single message I send you"). A reaction lands only when the model
 *  says it adds meaning, with at least this confidence. */
export const MIN_CONFIDENCE = 0.7;
/** The only emoji a reaction may be: a win, thanks or warmth, a bare ok, a joke, a big new ask taken on. Anything else
 *  the model offers (🎯 on a correction, 🧠 on a plan, 🤔 on a question) is none. */
export const ALLOWED = new Set(['🔥', '🎉', '🙏', '❤️', '👍', '✅', '😂', '💀', '🫡', '👀']);
/** Shape rules, measured on 200 of his real messages (12-15): the model put 👍/✅ on ordinary instructions ("Update",
 *  "ask for it again") and 🫡 on every order. A bare ok is a few ok-words and nothing else; a big new ask is not short. */
const ACK = new Set(['👍', '✅']);
const ASK = new Set(['🫡', '👀']);
const ACK_WORDS = new Set(['ok', 'okay', 'k', 'kk', 'yes', 'yep', 'yeah', 'yup', 'sure', 'approved', 'approve', 'go',
  'ahead', 'do', 'it', 'perfect', 'great', 'good', 'nice', 'cool', 'sounds', 'thanks', 'thank', 'you', 'ty', 'done',
  'lgtm', 'ship', 'alright', 'fine', 'agreed', 'exactly', 'correct', 'right', 'got', 'works', 'for', 'me']);
export const ACK_MAX_WORDS = 4;
export const ASK_MIN_WORDS = 12;
const wordsOf = (text: string) => text.toLowerCase().match(/[\p{L}\p{N}']+/gu) ?? [];
export function bareOk(text: string): boolean {
  if (text.includes('?')) return false;              // "done?", "ok?" is a status ask, not an ok
  const w = wordsOf(text);
  return w.length > 0 && w.length <= ACK_MAX_WORDS && w.every((x) => ACK_WORDS.has(x));
}

/** The guarded emoji, or null (no reaction). Null when the model gave none or a bad one, was unsure, when he is angry
 *  or upset (a serious message gets words, not an emoji), or when it would repeat the emoji he saw last (`last`: the
 *  seat's previous reaction and the fleet's, either of which he may have just seen). `why` names the guard. */
export function guard(d: Decision | null, text: string, last: (string | null)[] = []):
  { emoji: string | null; guarded: boolean; why: string | null } {
  if (!d || !d.emoji) return { emoji: null, guarded: false, why: null };
  if (!isEmoji(d.emoji)) return { emoji: null, guarded: true, why: 'not-emoji' };
  const emoji = d.emoji === '❤' ? '❤️' : d.emoji;   // the same heart without its variation selector
  if (!ALLOWED.has(emoji)) return { emoji: null, guarded: true, why: 'palette' };
  if (frustrated(text)) return { emoji: null, guarded: true, why: 'frustrated' };
  if (d.confidence < MIN_CONFIDENCE) return { emoji: null, guarded: true, why: 'unsure' };
  if (ACK.has(emoji) && !bareOk(text)) return { emoji: null, guarded: true, why: 'not-bare-ok' };
  if (ASK.has(emoji) && wordsOf(text).length < ASK_MIN_WORDS) return { emoji: null, guarded: true, why: 'not-big-ask' };
  if (last.includes(emoji)) return { emoji: null, guarded: true, why: 'repeat' };
  return { emoji, guarded: false, why: null };
}

/** A message the models must never see (codex-gm on #888): a secret by its shape (lib/redactSecrets.ts), a one-time
 *  code, or a password or code given in words. It gets no reaction, decided here. */
export function sensitive(text: string): boolean {
  if (redactSecrets(text).count > 0) return true;
  if (/\b(?:otp|2fa|mfa|one[- ]time|verification|passcode|pin|code)\b[^\n]{0,24}?\b\d{4,8}\b/i.test(text)) return true;
  return /\b(?:password|passwd|passcode|pwd|pin|secret|api[ _-]?key|token)\b\s*(?:is|:|=|was)\s*\S{3,}/i.test(text);
}

/** Lines typed into a seat by the fleet that the chat still draws as his: the router's inbox nudge (message-router.py),
 *  Arturo's call summary and relayed request, and a seat's own self-test probe. Never his words, so never a reaction. */
const NOT_HIS = [/^Check your inbox:/, /^Voice call ended:/, /^\[Arturo Voice\]:/, /^\[TEST\b/,
  /\bself-test, no action needed\)/];

/** A person's message the decider may react to: the chat's own operator bubble, never machine input. */
export function reactable(it: any): boolean {
  return !!it?.ref && personMessage(it);
}

/** The operator's own typed message (reactable without the ref): not machine input, a command, the fleet's ack
 *  "continue", an inbox nudge or a relayed call line. The card attach decider's "operator-opened turn" (card-attach.ts). */
export function personMessage(it: any): boolean {
  if (it?.kind !== 'text' || it.role !== 'user') return false;
  if (it.is_system || it.machine || it.voice_said || it.reaction_wake || it.call_id) return false;
  const t = String(it.text ?? '').trim();
  if (!t || t.startsWith('/') || /^continue\.?$/i.test(t)) return false;       // a command; the fleet's ack "continue"
  if (NOT_HIS.some((re) => re.test(t))) return false;
  return openerKind(it) === 'person';
}

interface Tail { offset: number; rest: string; sid: string; agent: string; parser: ReturnType<typeof logParser>;
  pending: Map<string, Pending>; reply: string; seen: number }
/** A working reaction waiting for its turn's end: what he saw before it, and its place in `landed`. */
interface Pending { text: string; emoji: string; at: number; before: (string | null)[]; seq: number }

export function startReactDecider(deps: ReactDeciderDeps): { stop: () => void; onPaneEvent: (file: string) => Promise<void>;
  beatOnce: () => void; inflight: () => Promise<void> } {
  const now = deps.now ?? Date.now;
  const panes = join(deps.orch, 'state', 'agent-events', 'panes');
  const offPath = join(deps.orch, 'state', 'react-decider.off');
  const logPath = join(deps.orch, 'logs', 'react-decider.jsonl');
  // The seat's hint (hooks/react_hint.py): its newest reaction, by SESSION id (the hook knows its session, not its seat).
  const lastPath = (sid: string) => join(deps.orch, 'state', 'react-decider', 'last', `${sid.replace(/[^A-Za-z0-9_-]/g, '_')}.json`);
  const tails = new Map<string, Tail>();
  const recent = new Map<string, string[]>();       // agent -> the operator's last messages (tone), oldest first
  const lastEmoji = new Map<string, string>();       // agent -> its newest reaction
  let lastAny: string | null = null;                 // the fleet's newest reaction (he reads every seat)
  // Every reaction and swap as it lands, fleet-wide, in order: a turn-end swap must not repeat one that landed after
  // its message (same seat or another) any more than the one before it (fenced review r1 on #937).
  const landed: { seq: number; emoji: string }[] = [];
  let seq = 0;
  const land = (agent: string, emoji: string): number => {
    lastEmoji.set(agent, emoji);
    lastAny = emoji;
    landed.push({ seq: ++seq, emoji });
    if (landed.length > 500) landed.splice(0, landed.length - 200);
    return seq;
  };
  const done = new Set<string>();                    // refs already decided (pass 1)
  const sameText = new Map<string, number>();        // agent + words -> when last taken
  const work = new Set<Promise<void>>();
  const startedAt = now();

  const log = (row: Record<string, unknown>) => {
    try { mkdirSync(dirname(logPath), { recursive: true }); appendFileSync(logPath, JSON.stringify({ ts: new Date(now()).toISOString(), ...row }) + '\n'); }
    catch { /* the log is bookkeeping, never a gate */ }
  };
  const off = () => existsSync(offPath);
  const track = (p: Promise<void>) => { work.add(p); p.finally(() => work.delete(p)); };

  /** The decider's own reaction on a message, or the agent's (null: none). */
  const current = (agent: string, ref: string): string | null => {
    const mine = (deps.reactions.list('agent-chat', agent)[ref] ?? [])
      .find((r) => r.reactor.kind === 'agent' && r.reactor.id === agent);
    return mine?.emoji ?? null;
  };
  /** Set (never toggle off): the store's toggle removes an emoji it already has. */
  const put = (agent: string, ref: string, emoji: string) => {
    if (current(agent, ref) === emoji) return;
    const change = deps.reactions.toggle({ surface: 'agent-chat', conv: agent, ref, reactor: { kind: 'agent', id: agent } }, emoji);
    deps.publish(change);
  };

  /** The seat's hint file: the reaction it now has, so its reply never repeats or narrates it (hooks/react_hint.py). */
  function hint(t: Tail, ref: string, emoji: string): void {
    try {
      const p = lastPath(t.sid);
      mkdirSync(dirname(p), { recursive: true });
      writeFileSync(p, JSON.stringify({ agent: t.agent, ref, emoji, at: new Date(now()).toISOString() }));
    } catch { /* the hint is a courtesy; the reply-side strip (lib/reaction-echo.ts) still holds */ }
  }

  async function pass1(t: Tail, it: any, pickedAt: number): Promise<void> {
    const text = stripPageContext(String(it.text ?? '')).trim();
    const agent = t.agent;
    const secret = sensitive(text);
    const tone = recent.get(agent) ?? [];
    if (!secret) recent.set(agent, [...tone, text].slice(-3));      // a flagged message never rides as context either
    if (off()) { log({ kind: 'decision', agent, ref: it.ref, outcome: 'off' }); return; }
    let d: Decision | null = null;
    let why = '', error: string | undefined;
    if (secret) why = 'sensitive';                                   // never sent to a model: no reaction, decided here
    else {
      try { d = await deps.decide({ agent, text, recent: tone, lastEmoji: lastEmoji.get(agent) ?? null }); }
      catch (e) { why = 'error'; error = String((e as any)?.message || e).slice(0, 120); }
      if (!d && !why) why = 'no-answer';
    }
    const before = [lastEmoji.get(agent) ?? null, lastAny];
    const g = guard(d, text, before);
    const row = { kind: 'decision', pass: 1, agent, ref: it.ref, model: d?.model ?? null, model_ms: d?.ms ?? null,
      emoji: g.emoji, raw: d?.emoji ?? null, intent: d?.intent ?? null, confidence: d?.confidence ?? null,
      guarded: g.guarded, why: g.why, frustrated: frustrated(text), fallback: why || null, ...(error ? { error } : {}),
      len: text.length };
    if (off()) { log({ ...row, outcome: 'off' }); return; }
    if (!g.emoji) {                                                  // the default: words only
      // An older reaction's hint, never used, must not tell the seat it reacted to THIS message (react_hint.py).
      try { rmSync(lastPath(t.sid), { force: true }); } catch { /* the hint is a courtesy */ }
      log({ ...row, outcome: 'none' });
      return;
    }
    if (current(agent, it.ref)) { log({ ...row, outcome: 'agent-already-reacted' }); return; }
    put(agent, it.ref, g.emoji);
    const mySeq = land(agent, g.emoji);
    const msgAt = Date.parse(it.ts) || pickedAt;
    log({ ...row, outcome: 'reacted', pickup_ms: now() - pickedAt, e2e_ms: now() - msgAt });
    if (WORKING.has(g.emoji)) t.pending.set(it.ref, { text, emoji: g.emoji, at: now(), before, seq: mySeq });
    hint(t, it.ref, g.emoji);
  }

  async function pass2(t: Tail, ref: string, p: Pending): Promise<void> {
    const agent = t.agent;
    if (off() || !t.reply) return;
    if (sensitive(p.text) || sensitive(t.reply)) { log({ kind: 'decision', pass: 2, agent, ref, outcome: 'sensitive-kept' }); return; }
    if (current(agent, ref) !== p.emoji) { log({ kind: 'decision', pass: 2, agent, ref, outcome: 'changed-since' }); return; }
    let d: Decision | null = null;
    try { d = await deps.decide({ agent, text: p.text, recent: [], lastEmoji: null, reply: t.reply, current: p.emoji }); }
    catch { return; }
    // Never the emoji he saw before this message, nor one that landed after its reaction (this seat or another), and
    // only with pass 1's confidence. Read after the await, so a swap that finished meanwhile counts.
    const near = new Set([...p.before, ...landed.filter((x) => x.seq > p.seq).map((x) => x.emoji)]);
    const swap = d?.emoji && OUTCOMES.has(d.emoji) && !near.has(d.emoji) && d.confidence >= MIN_CONFIDENCE ? d.emoji : null;
    const row = { kind: 'decision', pass: 2, agent, ref, model: d?.model, model_ms: d?.ms, raw: d?.emoji ?? null, from: p.emoji };
    if (!swap || swap === p.emoji) { log({ ...row, outcome: 'kept' }); return; }
    if (off() || current(agent, ref) !== p.emoji) { log({ ...row, outcome: 'changed-since' }); return; }
    put(agent, ref, swap);
    land(agent, swap);                                   // the newest emoji he sees appear
    hint(t, ref, swap);
    log({ ...row, emoji: swap, outcome: 'swapped' });
  }

  /** The lines the transcript gained since the last read (whole lines only), parsed as the chat parses a tail. */
  function readNew(path: string, t: Tail): any[] {
    let fd = -1;
    try {
      fd = openSync(path, 'r');
      const size = fstatSync(fd).size;
      if (size < t.offset) { t.offset = 0; t.rest = ''; t.parser = logParser(false); }   // truncated or replaced
      const n = Math.min(size - t.offset, MAX_LINE_BYTES);
      if (n <= 0) return [];
      const buf = Buffer.alloc(n);
      readSync(fd, buf, 0, n, t.offset);
      // A read from the log's first byte: its first user text is the spawn brief, as the chat reads it (atStart).
      const atStart = t.offset === 0 && !t.rest;
      t.offset += n;
      const chunk = t.rest + buf.toString('utf-8');
      const cut = chunk.lastIndexOf('\n');
      if (cut < 0) { t.rest = chunk; return []; }
      t.rest = chunk.slice(cut + 1);
      const lines = chunk.slice(0, cut).split('\n').filter((l) => l.trim());
      const got = t.parser.full(lines);
      return stampRefs(t.parser.finish(got.items, got.state, atStart), t.sid);
    } catch { return []; } finally { if (fd >= 0) try { closeSync(fd); } catch { /* closed */ } }
  }

  async function onPaneEvent(file: string): Promise<void> {
    let ev: any;
    try { ev = JSON.parse(readFileSync(file, 'utf-8')); } catch { return; }
    const sid = String(ev?.session_id ?? ''), path = String(ev?.transcript_path ?? '');
    if (!sid || !path) return;
    const agent = deps.ownerOf(sid);
    if (!agent) return;
    const pickedAt = now();
    let t = tails.get(path);
    if (!t || t.sid !== sid || t.agent !== agent) {
      let size = 0;
      try { size = statSync(path).size; } catch { return; }
      t = { offset: Math.max(0, size - FIRST_READ_BYTES), rest: '', sid, agent, parser: logParser(false),
        pending: new Map(), reply: '', seen: pickedAt };
      tails.set(path, t);
      if (t.offset > 0) {   // start at the first whole line inside the read window
        let fd = -1;
        try {
          fd = openSync(path, 'r');
          const buf = Buffer.alloc(Math.min(65536, size - t.offset));
          readSync(fd, buf, 0, buf.length, t.offset);
          const nl = buf.indexOf(10);
          t.offset = nl >= 0 ? t.offset + nl + 1 : size;
        } catch { t.offset = size; } finally { if (fd >= 0) try { closeSync(fd); } catch { /* closed */ } }
      }
    }
    t.seen = pickedAt;
    processTail(path, t, String(ev?.event ?? ''));
  }

  /** Read what the transcript gained and act on it; `event` is the hook's ('' on a beat of the size check). */
  function processTail(path: string, t: Tail, event: string): void {
    const agent = t.agent;
    const pickedAt = now();
    const items = readNew(path, t);
    for (const it of items) {
      if (it?.kind === 'text' && it.role === 'assistant' && String(it.text ?? '').trim()) {
        t.reply = String(it.text).trim().split('\n').find((l: string) => l.trim()) ?? '';
        continue;
      }
      if (!reactable(it) || done.has(it.ref)) continue;
      done.add(it.ref);
      const at = Date.parse(it.ts);
      if (Number.isFinite(at) && (pickedAt - at > STALE_MS || at < startedAt - 5_000)) continue;
      // The same words again within two minutes (a mid-turn copy the log later records as a turn): one reaction.
      const key = `${agent}\u0000${String(it.text ?? '').trim()}`;
      const seenAt = sameText.get(key);
      if (seenAt !== undefined && pickedAt - seenAt < STALE_MS) continue;
      sameText.set(key, pickedAt);
      if (sameText.size > 500) for (const [k, v] of sameText) if (pickedAt - v > STALE_MS) sameText.delete(k);
      t.reply = '';
      track(pass1(t, it, pickedAt).catch(() => {}));
    }
    // The turn ended: the hook's Stop (state idle) with a reply read. Each working reaction gets one second pass.
    if (event === 'Stop' && t.pending.size && t.reply) {
      const pend = [...t.pending];
      t.pending.clear();
      for (const [ref, p] of pend) track(pass2(t, ref, p).catch(() => {}));
    }
    if (done.size > 5000) { const keep = [...done].slice(-2000); done.clear(); keep.forEach((r) => done.add(r)); }
  }

  let watcher: FSWatcher | null = null;
  const timers = new Map<string, NodeJS.Timeout>();
  if (!deps.noWatch) {
    try {
      mkdirSync(panes, { recursive: true });
      watcher = watch(panes, (_type, name) => {
        const f = String(name ?? '');
        if (!/^\d+\.json$/.test(f)) return;           // <pane>.json only: not .agents.json, not the hook's .tmp
        clearTimeout(timers.get(f));
        timers.set(f, setTimeout(() => { timers.delete(f); void onPaneEvent(join(panes, f)).catch(() => {}); }, 15));
      });
      watcher.on('error', (e) => console.warn(`[react-decider] watch stopped: ${String(e)}`));
    } catch (e) { console.warn(`[react-decider] not watching: ${String(e)}`); }
  }

  // The size check: the hook fires BEFORE the CLI writes the message's line, and a message sent mid-turn is written
  // with no hook at all (its queued_command line), so a stat of each recently active transcript every BEAT_MS finds
  // it within a beat. A stat only; a read only when the file grew.
  const beat = deps.noWatch ? null : setInterval(() => beatOnce(), BEAT_MS);
  beat?.unref?.();
  function beatOnce(): void {
    const t0 = now();
    for (const [path, t] of tails) {
      if (t0 - t.seen > ACTIVE_MS) { if (!t.pending.size) tails.delete(path); continue; }
      let size = -1;
      try { size = statSync(path).size; } catch { continue; }
      if (size > t.offset) processTail(path, t, '');
    }
  }

  return {
    stop: () => { watcher?.close(); if (beat) clearInterval(beat); for (const t of timers.values()) clearTimeout(t); timers.clear(); },
    beatOnce,
    onPaneEvent,
    inflight: async () => { while (work.size) await Promise.all([...work]); },
  };
}

/** Feedback for the daily hit line: the operator's reaction on an agent's message (never message text). */
export function feedbackLogger(orch: string, now: () => number = Date.now): (change: ReactionChange) => void {
  const logPath = join(orch, 'logs', 'react-decider.jsonl');
  return (c) => {
    if (c.surface !== 'agent-chat' || c.reactor.kind !== 'user') return;
    try { mkdirSync(dirname(logPath), { recursive: true });
      appendFileSync(logPath, JSON.stringify({ ts: new Date(now()).toISOString(), kind: 'feedback', agent: c.conv, ref: c.ref, emoji: c.emoji }) + '\n'); }
    catch { /* bookkeeping */ }
  };
}
