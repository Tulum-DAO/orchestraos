/**
 * Each seat's last_preview (lib/lastPreview.ts), kept warm in the background so GET /api/agents and the status stream
 * only READ a map: the list route answers at its usual speed, whatever the seats' logs weigh.
 *
 * Per seat: its transcript path (resolveTranscriptPath, re-resolved at most every PATH_TTL_MS, or at once when the
 * file is gone) and the file's size + mtime. A refresh re-reads a seat's chat only when that signature moved, through
 * the parsed-log cache (normalizeTranscriptFile tail-first, the SSE tailer's read): the newest PREVIEW_WINDOWS[0] shown
 * items, then wider windows while a busy seat's tail is all work, then (a generation with no line yet, e.g. just after
 * a rotation) the stitched chat across generations, as the page shows it (chatItemsFor). Refreshes run one at a time,
 * yielding between seats; a seat that throws keeps its last value.
 */
import { statSync } from 'fs';
import { chatItemsFor, normalizeTranscriptFile, resolveTranscriptPath } from '../routes/chat-transcript.js';
import { lastPreviewOf, type LastPreview } from '../lib/lastPreview.js';

/** How often a seat's transcript PATH is resolved again (a rotation or a new session moves it). */
export const PATH_TTL_MS = 60_000;
/** Shown items read off the end of a chat to find its newest conversation line, widened while none qualifies. */
export const PREVIEW_WINDOWS = [60, 400, 2000] as const;

export interface PreviewDeps {
  resolve: (agentId: string) => { path: string | null; sid: string | null };
  sig: (path: string) => string | null;
  items: (path: string, agentId: string, sid: string | null, limit: number) => readonly any[];
  stitched: (agentId: string, limit: number) => readonly any[];
  now: () => number;
}

const realDeps: PreviewDeps = {
  resolve: resolveTranscriptPath,
  sig: (path) => { try { const s = statSync(path); return `${s.size}:${s.mtimeMs}`; } catch { return null; } },
  items: (path, agentId, sid, limit) =>
    normalizeTranscriptFile(path, agentId, sid, limit, path.includes('antigravity-cli'), false, false, false, true).items,
  stitched: (agentId, limit) => chatItemsFor(agentId, limit),
  now: () => Date.now(),
};

interface Entry { path: string | null; sid: string | null; resolvedAt: number; sig: string | null; value: LastPreview | null }

export function createPreviewCache(deps: PreviewDeps = realDeps) {
  const entries = new Map<string, Entry>();
  let running: Promise<void> | null = null;
  const queued = new Set<string>();

  function previewFrom(path: string, agentId: string, sid: string | null): LastPreview | null {
    for (const limit of PREVIEW_WINDOWS) {
      const items = deps.items(path, agentId, sid, limit);
      const found = lastPreviewOf(items);
      if (found) return found;
      if (items.length < limit) break;      // the whole generation read: nothing in it qualifies
    }
    return lastPreviewOf(deps.stitched(agentId, PREVIEW_WINDOWS[1]));
  }

  function refreshOne(agentId: string): void {
    const now = deps.now();
    let e = entries.get(agentId);
    if (!e || now - e.resolvedAt >= PATH_TTL_MS || (e.path && deps.sig(e.path) === null)) {
      const r = deps.resolve(agentId);
      e = { path: r.path, sid: r.sid, resolvedAt: now, sig: e?.path === r.path ? e.sig : null, value: e?.value ?? null };
      entries.set(agentId, e);
    }
    if (!e.path) { e.sig = null; e.value = null; return; }
    const sig = deps.sig(e.path);
    if (sig === null) { e.sig = null; e.value = null; return; }
    if (sig === e.sig) return;
    e.value = previewFrom(e.path, agentId, e.sid);
    e.sig = sig;
  }

  return {
    /** The seat's preview as last computed, or null (never computed, no chat, nothing qualifies). Never reads a file. */
    get(agentId: string): LastPreview | null { return entries.get(agentId)?.value ?? null; },
    /** Bring these seats up to date in the background, one at a time. A call while a pass runs adds to the next one. */
    refresh(agentIds: Iterable<string>): Promise<void> {
      for (const id of agentIds) if (id) queued.add(id);
      if (running) return running;
      running = (async () => {
        try {
          while (queued.size) {
            const id = queued.values().next().value as string;
            queued.delete(id);
            await new Promise<void>((r) => setImmediate(r));
            try { refreshOne(id); } catch { /* keep the last value */ }
          }
        } finally { running = null; }
      })();
      return running;
    },
  };
}

export const previews = createPreviewCache();
