/**
 * seatWindow.ts — the last window of each seat's chat this page has drawn (switching agents used to leave the
 * last one's chat on screen for seconds). On a switch the chat is drawn again for the new seat at once from here, then
 * refreshed by its own read; a seat never opened shows the loading line. In memory only, for this page's life, and
 * only the newest MAX_SEATS seats (a window is up to 150 items). Pure apart from the one Map.
 */
import type { ChatItem } from './transcript';

export const MAX_SEATS = 24;
/** A window read this recently is not read again ahead of a click. */
export const FRESH_MS = 30_000;
/** The newest rows kept per seat: a revisit draws a window at once and pages the rest (the chat itself holds more). */
export const CACHED_ITEMS = 150;
const windows = new Map<string, ChatItem[]>();
const readAt = new Map<string, number>();
const inFlight = new Set<string>();

/** The window last drawn for this seat, or undefined (never opened, or dropped as the oldest). */
export function cachedWindow(agentId: string): ChatItem[] | undefined {
  return windows.get(agentId);
}

/** Keep this seat's window (newest use last; the oldest seat is dropped past MAX_SEATS). An empty window is not kept:
 *  it would draw "no messages" for a seat that has them. */
export function rememberWindow(agentId: string, items: ChatItem[]): void {
  if (!agentId || !items.length) return;
  windows.delete(agentId);
  windows.set(agentId, items.length > CACHED_ITEMS ? items.slice(-CACHED_ITEMS) : items);
  readAt.set(agentId, Date.now());
  while (windows.size > MAX_SEATS) { const old = windows.keys().next().value as string; windows.delete(old); readAt.delete(old); }
}

/** Read a seat's window ahead of a click (a pointer resting on its row, a finger landing on it), so the switch draws it
 *  at once. Once per seat at a time; not again while its window is FRESH_MS old or less. `read` is the transcript read
 *  (lib/transcript fetchTranscript); a failure keeps whatever was there. Resolves whether it read. */
export async function prefetchWindow(agentId: string, read: (id: string) => Promise<{ items?: ChatItem[] }>,
  now: number = Date.now()): Promise<boolean> {
  if (!agentId || inFlight.has(agentId)) return false;
  const at = readAt.get(agentId);
  if (at !== undefined && now - at < FRESH_MS) return false;
  inFlight.add(agentId);
  try {
    const r = await read(agentId);
    rememberWindow(agentId, r.items ?? []);
    return true;
  } catch {
    return false;
  } finally {
    inFlight.delete(agentId);
  }
}

/** Tests only. */
export function forgetWindows(): void { windows.clear(); readAt.clear(); inFlight.clear(); }
