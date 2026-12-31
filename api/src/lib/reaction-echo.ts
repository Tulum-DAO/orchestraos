/**
 * No echo (gm msg_0d00c659, the operator 12-08: "Fix it so that doesn't happen again because that's not okay"): gm
 * reacted 😎 on his message, then opened its text reply with "😎 ...". A seat's reply in a turn the OPERATOR opened drops
 * leading copies of the emoji that same seat put on the operator message it answers (the nearest operator-words row
 * above it; mail and machine rows skipped), with the spaces and light punctuation after them (, . ! : ; – —). The rule
 * is the web's (avatar-dev r105, msg_81bf9503 + msg_7e456a5e) so every surface draws the same reply: the poll route,
 * the SSE tailer, and every reader of finishWindow (the replies route the away card reads, the apps through the
 * gateway). The same emoji with or without U+FE0F counts; a skin-tone or ZWJ variant does not. An emoji elsewhere, a
 * reply in a turn mail or a hook opened, and a reply that is ONLY the emoji (no empty bubble) are left as written. The
 * hint (hooks/react_hint.py) asks the seat not to do it; this holds when it does anyway. Each strip is logged once.
 */
import { appendFileSync, existsSync, mkdirSync } from 'fs';
import { join, dirname } from 'path';
import Database from 'better-sqlite3';
import { baseId } from './agentIdentity.js';
import { openerKind } from './audience.js';

const segmenter = new Intl.Segmenter('en', { granularity: 'grapheme' });
const bare = (e: string) => e.replace(/\uFE0F/g, '');

/** The text without its leading copies of `emoji` and the spaces/light punctuation after them; null when it does not
 *  open with that emoji, or would be empty without it. */
export function withoutLeadingCopies(text: string, emoji: string): string | null {
  const want = bare(emoji);
  let pos = 0, end = 0, copies = 0;          // end: just after the last leading copy (spaces between copies included)
  for (const { segment } of segmenter.segment(text)) {
    if (/^\s+$/.test(segment)) { pos += segment.length; continue; }
    if (bare(segment) === want) { pos += segment.length; end = pos; copies++; continue; }
    break;
  }
  if (!copies) return null;
  const rest = text.slice(end);
  if (rest && !/^[\s,.!:;\u2013\u2014]/.test(rest)) return null;   // glued to a word: not a stand-in
  const out = rest.replace(/^[\s,.!:;\u2013\u2014]+/, '');
  return out ? out : null;
}

/** The seat's own reaction per operator message: ref -> emoji. */
export type ReactedRefs = (agentId: string) => ReadonlyMap<string, string>;

const logged = new Set<string>();

/** An operator's own words: a user text row that is not mail, a card answer, a hook line or the spawn brief. */
const operatorWords = (it: any) => it?.kind === 'text' && it.role === 'user' && !it.is_system && !it.machine
  && !it.reaction_wake && openerKind(it) === 'person';

/** Copies of the replies whose leading emoji echoes the seat's reaction on the message they answer. */
export function stripReactionEchoes(items: any[], agentId: string, reacted: ReactedRefs, orch?: string): any[] {
  let map: ReadonlyMap<string, string>;
  try { map = reacted(agentId); } catch { return items; }
  if (!map.size) return items;
  let personTurn = false;
  let answered: string | null = null;
  let changed = false;
  const out = items.map((it) => {
    if (it?.kind === 'text' && it.role === 'user') {
      // A seat's mail typed in mid-turn (continues_turn, lib/audience.ts) stays inside his turn.
      if (!it.mid_turn && it.continues_turn !== true) { personTurn = operatorWords(it); answered = personTurn ? (it.ref ?? null) : null; }
      else if (personTurn && operatorWords(it) && String(it.text ?? '').trim() && !it.wake) answered = it.ref ?? answered;    // a message sent mid-turn (never an emptied wake line)
      return it;
    }
    if (!personTurn || !answered || it?.kind !== 'text' || it.role !== 'assistant' || typeof it.text !== 'string') return it;
    const emoji = map.get(answered);
    if (!emoji) return it;
    const text = withoutLeadingCopies(it.text, emoji);
    if (text === null) return it;
    changed = true;
    const key = `${agentId}|${it.uuid ?? it.ref ?? it.ts}`;
    if (orch && !logged.has(key)) {
      logged.add(key);
      if (logged.size > 5000) logged.clear();
      try {
        const p = join(orch, 'logs', 'react-decider.jsonl');
        mkdirSync(dirname(p), { recursive: true });
        appendFileSync(p, JSON.stringify({ ts: new Date().toISOString(), kind: 'echo-strip', agent: agentId, ref: answered,
          reply: it.ref ?? it.uuid ?? null, emoji }) + '\n');
      } catch { /* bookkeeping */ }
    }
    return { ...it, text };
  });
  return changed ? out : items;
}

/** The refs the seat (its root id) holds an agent reaction on, with that emoji, read-only from <data dir>/state/reactions.db (never
 *  created or migrated here: a reader must not write the store), kept for KEEP_MS per seat. Empty when absent. */
const KEEP_MS = 1000;
const kept = new Map<string, { at: number; refs: ReadonlyMap<string, string> }>();
export function storeReactedRefs(orch: string): ReactedRefs {
  return (agentId) => {
    const root = baseId(agentId);
    const k = kept.get(`${orch}|${root}`);
    if (k && Date.now() - k.at < KEEP_MS) return k.refs;
    let refs: ReadonlyMap<string, string> = new Map();
    const path = join(orch, 'state', 'reactions.db');
    if (existsSync(path)) {
      let db: Database.Database | null = null;
      try {
        db = new Database(path, { readonly: true, fileMustExist: true });
        db.pragma('busy_timeout = 500');
        refs = new Map((db.prepare(`SELECT ref, emoji FROM reactions WHERE surface = 'agent-chat' AND conv = ? AND reactor_kind = 'agent'
          AND reactor_id = ?`).all(root, root) as { ref: string; emoji: string }[]).map((r) => [r.ref, r.emoji]));
      } catch { /* no table yet, busy: no strip this read */ } finally { try { db?.close(); } catch { /* closed */ } }
    }
    kept.set(`${orch}|${root}`, { at: Date.now(), refs });
    if (kept.size > 500) kept.clear();
    return refs;
  };
}
