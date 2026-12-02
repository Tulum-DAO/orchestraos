/**
 * catchUp.ts — opening a chat where you left it (gm msg_b387d7bd, Shaw 2026-12-02: "I haven't seen ANYTHING since"
 * 23:49). The first read is the newest 40 items, which on a busy seat is a few minutes of tool work and none of the
 * operator's own messages; older pages were read only when the reader scrolled near the top, so a reader who never
 * scrolled saw that slice alone and read it as "nothing happened".
 *
 *   needsOlder   keep reading older pages, on open and whenever the first page moves on, until the operator's LAST
 *                message is in the loaded set (everything after it is loaded too, so the reply after it is), at most
 *                CATCH_UP_PAGES pages per visit.
 *   unreadTarget where the chat opens once caught up: the first reply after the operator's last message (or after the
 *                last one seen here, when that is newer), with how many replies follow from there; null = the newest
 *                message, as before (nothing unread above it).
 *   readSeen / writeSeen  the newest reply seen in this browser per seat (seen = drawn at the bottom of a visible page).
 *
 * Pure apart from the storage, which is passed in (localStorage by default; a store that throws is no mark).
 */

/** At most this many older pages are read per visit to catch up (100 items each). */
export const CATCH_UP_PAGES = 10;

import { operatorUserId } from '../runtimeConfig';
import { machineKindOf } from '../systemMessages';

/** A render node as far as catching up reads it (lib/transcript.ts RenderNode). */
export interface CatchUpNode {
  kind: string; key: string; ts?: string; isSystem?: boolean; machine?: string; interim?: boolean; text?: string;
  queued?: boolean; midTurn?: boolean; byOperator?: boolean;
  entries?: readonly { agent?: string; machine?: string }[];
}

/** The operator's own words, delivered: a user row that is not the system's (a brief, a boot line), not a machine line
 *  (a relay, a card's answer: by the server's tag, or by its words where a row carries none: "[MSG from ...]", a digest,
 *  a task notification) and not still held (queued: the agent does not have it yet); or a drained batch holding a
 *  message of his (a batch is most often agents' mail taken in mid-turn: its entries name their senders,
 *  lib/agentMessage batchEntryMail). gm msg_ea1619b5: his last message is his own row, never a mail row. */
export function isOperatorNode(n: CatchUpNode, operator: string = operatorUserId()): boolean {
  if (n.kind === 'user') return !n.isSystem && !n.machine && !n.queued && !machineKindOf(n.text ?? '');
  return n.kind === 'queued_batch' && (n.entries ?? []).some((e) => e.agent?.trim() === operator && !e.machine);
}

export function lastOperatorIndex(nodes: readonly CatchUpNode[]): number {
  for (let i = nodes.length - 1; i >= 0; i--) if (isOperatorNode(nodes[i])) return i;
  return -1;
}

/** His last message is loaded, and so is the line that opened its turn: whether that turn is his is decided there
 *  (lib/transcript buildRenderList byOperator). A steer of his (mid-turn) or a drained batch of his opens nothing: the
 *  opener is the user line before it (codex r70b r2: a page that starts mid-turn would misjudge his turn's reply). */
export function anchorKnown(nodes: readonly CatchUpNode[]): boolean {
  const op = lastOperatorIndex(nodes);
  if (op < 0) return false;
  const n = nodes[op];
  if (n.kind === 'user' && !n.midTurn) return true;
  for (let i = op - 1; i >= 0; i--) { const m = nodes[i]; if (m.kind === 'user' && !m.midTurn && !m.queued) return true; }
  return false;
}

/** Read one more older page now? Only while none is being read, the thread has more, this visit has read fewer than
 *  `max`, and the operator's last message (with its turn's opener) is not in the loaded set yet. */
export function needsOlder({ nodes, hasOlder, loading, pagesRead, max = CATCH_UP_PAGES }: {
  nodes: readonly CatchUpNode[]; hasOlder: boolean; loading: boolean; pagesRead: number; max?: number;
}): boolean {
  return !loading && hasOlder && pagesRead < max && !anchorKnown(nodes);
}

const timeOf = (ts?: string | null) => { const t = ts ? Date.parse(ts) : NaN; return Number.isFinite(t) ? t : null; };

/** Where the chat opens: the first reply to the operator (a reply in a turn his own message started: the chat marks it
 *  byOperator from the turn's opening line, lib/transcript buildRenderList; a turn's words, not its folded narration) after
 *  his last message and newer than `seenTs` (the newest reply already seen here), `fallbackKey` his message itself (a
 *  reply folded into a tool strip has no row of its own), and `replies` how many such replies are unseen. Only turns HE
 *  started count (gm msg_ea1619b5): agents' mail, a hook, a cron or a reaction starting one is not a reply to him, nor is
 *  a turn mail started that he steered mid-way. Null when none is unseen, or it is the newest row, tool work aside (the
 *  chat's usual place, the bottom, already shows it). */
export function unreadTarget(nodes: readonly CatchUpNode[], seenTs: string | null):
    { key: string; fallbackKey: string | null; replies: number } | null {
  const op = lastOperatorIndex(nodes);
  if (op < 0) return null;
  const seen = timeOf(seenTs);
  let first = -1, replies = 0;
  for (let i = op + 1; i < nodes.length; i++) {
    const n = nodes[i];
    if (n.kind !== 'assistant' || n.interim || !n.byOperator) continue;   // narration is folded: no row
    const t = timeOf(n.ts);
    if (seen !== null && !(t !== null && t > seen)) continue;
    if (first < 0) first = i;
    replies++;
  }
  if (first < 0 || nodes.slice(first + 1).every(belowNewest)) return null;
  return { key: nodes[first].key, fallbackKey: nodes[op].key, replies };
}

/** What may follow the newest row and still leave it the bottom's: tool work, thinking, folded narration (a reply
 *  with only these after it is what the chat already opens on; r74: jumping to it flashed the line). */
const belowNewest = (n: CatchUpNode) => n.kind === 'tool' || n.kind === 'thinking' || (n.kind === 'assistant' && !!n.interim);

/** The line over the chat when it opens on unread replies. */
export function catchUpLine(replies: number): string {
  return `${replies} ${replies === 1 ? 'reply' : 'replies'} since you last looked`;
}

/** The newest agent reply in the loaded set (what a reader at the bottom has seen). */
export function newestReplyTs(nodes: readonly CatchUpNode[]): string | null {
  for (let i = nodes.length - 1; i >= 0; i--) if (nodes[i].kind === 'assistant' && nodes[i].ts) return nodes[i].ts!;
  return null;
}

type Store = Pick<Storage, 'getItem' | 'setItem'>;
const SEEN_KEY = (agentId: string) => `orchestra.chatSeen.${agentId}`;
const defaultStore = (): Store | null => { try { return typeof localStorage === 'undefined' ? null : localStorage; } catch { return null; } };

export function readSeen(agentId: string, store: Store | null = defaultStore()): string | null {
  try { return store?.getItem(SEEN_KEY(agentId)) ?? null; } catch { return null; }
}

/** Never moves back: a mark is only replaced by a newer one. */
export function writeSeen(agentId: string, ts: string | null, store: Store | null = defaultStore()): void {
  const t = timeOf(ts);
  if (t === null || !store) return;
  try {
    const prev = timeOf(store.getItem(SEEN_KEY(agentId)));
    if (prev === null || t > prev) store.setItem(SEEN_KEY(agentId), ts!);
  } catch { /* no mark: the chat opens after the operator's last message */ }
}
