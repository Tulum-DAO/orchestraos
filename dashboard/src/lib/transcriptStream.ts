/**
 * Transcript live-stream client (F1) — SSE backfill + tail + resume, with the
 * existing interval poll as the fallback lane.
 *
 * Protocol (GET /api/agents/:id/transcript/stream, server transcript-stream.ts):
 *   event: snapshot  -> full backfill (F0 v2 items + render_items); replaces list
 *   event: delta     -> only the newly-appended items; appended to list
 *   id: opaque (<tag>:<sequence> on the server) — the browser replays it as
 *   Last-Event-ID on auto-reconnect, so a resume receives just the missed tail
 *   (no refetch). This module never reads it.
 *   event: live_text -> a headless seat's reply still being written (LiveTextEvent);
 *                       no id, text '' clears. See liveTextOf.
 *
 * GUARDRAILS (locked, DEC-1787826639):
 *  - Additive: on stream failure we surrender to the caller's poll path
 *    (onFallback) — the working 3s poll never regresses.
 *  - Items are F0 contract shapes (ChatItem from the generated types). This
 *    module never re-derives summaries or flattens tool calls.
 *  - Live agent STATE (working/idle/…) is NOT in this lane.
 */
import type { ChatItem, LiveTextEvent } from './transcript.gen';
import type { LiveText } from './threadKit/view';
import { answeringWake, couldBeQuiet } from './wakeQuiet';
import { stripAckMarker } from './ackMarker';
import { transcriptUrl } from './transcriptUrl';
import { joinTail, transcriptKey } from './threadKit/paging';

export interface TranscriptStreamEvent {
  type: 'snapshot' | 'delta';
  id: string;
  agent_id: string;
  session_id: string | null;
  grammar_version: number;
  items: ChatItem[];
  render_items?: unknown[];
  reset?: boolean;
}

/** Bound on the client-held item list (windows merge into it, deltas accrue; older pages are held apart). */
export const MAX_CLIENT_ITEMS = 1500;

/** A window read (a stream snapshot, a poll answer) merged into the thread already drawn, never replacing it (a chat
 *  fell to one bubble while its route took 11-20 s): an empty window keeps the thread; one that
 *  meets the thread keeps every row above it, and its own copies win from where they meet (a reply grew, a result
 *  arrived, a held message was delivered: lib/threadKit/paging.ts joinTail); one that does not meet it at all is
 *  another conversation, or a jump past it, and is drawn alone (scrolling up reads the rest back,
 *  lib/threadKit/useOlderPages.ts). */
export function mergeWindow<T extends object>(prev: T[], next: T[]): T[] {
  const out = joinTail(prev, next, transcriptKey).items;
  return out.length > MAX_CLIENT_ITEMS ? out.slice(-MAX_CLIENT_ITEMS) : out;
}

/** The poll lane's cadence, and its ceiling while the route keeps failing. */
export const POLL_MS = 3000;
export const POLL_MAX_MS = 30_000;

/** The wait before the next poll read: the cadence after an answer, twice the last wait (up to the ceiling) after a
 *  failure. The poll reads one at a time, so a slow route never has reads piling up and landing out of order. */
export function nextPollDelay(lastMs: number, ok: boolean): number {
  return ok ? POLL_MS : Math.min(POLL_MAX_MS, Math.max(POLL_MS, lastMs) * 2);
}

/** Consecutive onerror count (without an intervening open) that triggers poll fallback. */
const FALLBACK_AFTER_ERRORS = 3;

export function shouldFallback(consecutiveErrors: number): boolean {
  return consecutiveErrors >= FALLBACK_AFTER_ERRORS;
}

/** The stream's list, and whether its last snapshot was empty. */
export interface StreamState { items: ChatItem[]; afterEmpty: boolean }

/** Pure stream reducer: a snapshot merges (mergeWindow), a delta appends, the list stays bounded. An empty snapshot,
 *  with or without a session (a reset too), is never an empty chat: the thread stays (during an API
 *  restart a chat redrew as its cards alone; a slow route's reconnect left one bubble). After one,
 *  the server's tail has started from nothing, so its next delta is the whole transcript from offset 0 (api
 *  services/transcript-tail.ts): that delta merges too, so the same chat is drawn once and a new one (a /clear, a new
 *  session) takes over. */
export function reduceStream(s: StreamState, ev: TranscriptStreamEvent): StreamState {
  if (ev.type === 'snapshot') return { items: mergeWindow(s.items, ev.items), afterEmpty: !ev.items.length };
  if (!ev.items.length) return s;
  if (s.afterEmpty) return { items: mergeWindow(s.items, ev.items), afterEmpty: false };
  const next = [...s.items, ...ev.items];
  return { items: next.length > MAX_CLIENT_ITEMS ? next.slice(-MAX_CLIENT_ITEMS) : next, afterEmpty: false };
}

/** reduceStream for one event on a list (no empty snapshot before it). */
export function applyStreamEvent(items: ChatItem[], ev: TranscriptStreamEvent): ChatItem[] {
  return reduceStream({ items, afterEmpty: false }, ev).items;
}

/** The poll's answer as the thread: an answer with an error and no items (the route's 200 "no transcript resolved"
 *  while the API restarts) keeps the thread on screen; anything else replaces it. */
export function pollItems<T>(prev: T[], r: { items?: T[]; error?: string | null }): T[] {
  const items = r.items || [];
  return !items.length && r.error ? prev : items;
}

/** The live words to draw after the thread: the blocks whose finished line is not among `items` yet (the server
 *  drops a block once the transcript has it, a beat after the delta that brought it; this closes that gap so the
 *  words are never drawn twice). Null when nothing is live, or when the answer to a reaction wake could still be a
 *  quiet one. */
export function liveTextOf(ev: LiveTextEvent | null, items: readonly object[]): LiveText | null {
  if (!ev || !Array.isArray(ev.blocks) || !ev.blocks.length) return null;
  const landed = new Set<string>();
  for (const it of items) { const u = (it as { uuid?: unknown }).uuid; if (typeof u === 'string') landed.add(u); }
  // A closing ack marker is never drawn, not even half written while the turn goes on (lib/ackMarker.ts).
  const blocks = ev.blocks.filter((b) => !(b.uuid && landed.has(b.uuid)))
    .map((b) => ({ uuid: b.uuid, text: stripAckMarker(b.text, { partial: !ev.done }) })).filter((b) => b.text.trim());
  const text = blocks.map((b) => b.text).join('\n\n');
  if (!text.trim()) return null;
  // Answering a reaction wake: NO_REPLY, a "no reply" phrase or an emoji is hidden once written (the server drops it),
  // so while the words could still become one, nothing is live: no "Typing…", no live bubble (lib/wakeQuiet.ts).
  if (answeringWake(items) && couldBeQuiet(text)) return null;
  // Each block is drawn (and revealed, and handed off to its transcript row) on its own.
  return { text, blocks, ...(ev.done ? { done: true } : {}) };
}

export interface TranscriptStreamHandlers {
  /** Called with the full (reduced) item list after every snapshot/delta. */
  onItems: (items: ChatItem[]) => void;
  /** A live_text frame (headless seats only); text '' = nothing live. */
  onLiveText?: (ev: LiveTextEvent) => void;
  /** A compaction notice started or finished (lib/compaction.ts): the same object the transcript's items carry. */
  onCompaction?: (notice: unknown) => void;
  /** What the agent is doing now (lib/liveStep.ts), on connect and on each change; `kind: null` = nothing to show. */
  onStep?: (step: unknown) => void;
  /** Called once when the stream is abandoned — caller starts the interval poll. */
  onFallback: () => void;
}

/**
 * Open the SSE stream for an agent. Returns a disposer. If EventSource is
 * unavailable or the stream keeps erroring, calls onFallback exactly once —
 * the caller then runs today's poll path.
 */
export function subscribeTranscriptStream(
  agentId: string,
  limit: number,
  handlers: TranscriptStreamHandlers,
  opts: { subagentId?: string } = {},
): () => void {
  if (typeof EventSource === 'undefined') {
    handlers.onFallback();
    return () => {};
  }

  const url = transcriptUrl(agentId, { limit, stream: true, subagentId: opts.subagentId });
  const es = new EventSource(url);
  let state: StreamState = { items: [], afterEmpty: false };
  let consecutiveErrors = 0;
  let disposed = false;

  const handle = (raw: MessageEvent) => {
    try {
      const ev = JSON.parse(raw.data) as TranscriptStreamEvent;
      state = reduceStream(state, ev);
      handlers.onItems(state.items);
    } catch { /* malformed frame — ignore; next snapshot heals */ }
  };

  es.addEventListener('snapshot', handle);
  es.addEventListener('delta', handle);
  es.addEventListener('live_text', (raw: MessageEvent) => {
    try { handlers.onLiveText?.(JSON.parse(raw.data) as LiveTextEvent); } catch { /* malformed frame: the next one heals */ }
  });
  es.addEventListener('compaction', (raw: MessageEvent) => {
    try { handlers.onCompaction?.(JSON.parse(raw.data)); } catch { /* malformed frame: the transcript's items still carry it */ }
  });
  es.addEventListener('step', (raw: MessageEvent) => {
    try { handlers.onStep?.(JSON.parse(raw.data)); } catch { /* malformed frame: the next change heals */ }
  });
  es.onopen = () => { consecutiveErrors = 0; };
  es.onerror = () => {
    consecutiveErrors++;
    if (shouldFallback(consecutiveErrors) && !disposed) {
      disposed = true;
      es.close();
      handlers.onFallback();
    }
  };

  return () => {
    disposed = true;
    es.close();
  };
}
