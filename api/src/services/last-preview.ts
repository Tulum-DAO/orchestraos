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
 *
 * Only a Claude log can be read from its tail. A Grok, Codex or Antigravity log is parsed WHOLE on every change (the
 * log cache cannot chunk or append those grammars): a 100 MB grok session took ~3.5 s of the API's one thread per
 * refresh, and it grows all day. Above PREVIEW_WHOLE_MAX_BYTES such a seat has no preview (null) rather than stall the API.
 */
import { closeSync, openSync, readSync, statSync } from 'fs';
import { chatItemsFor, looksLikeCodex, looksLikeGrok, normalizeTranscriptFile, resolveTranscriptPath } from '../routes/chat-transcript.js';
import { lastPreviewOf, type LastPreview } from '../lib/lastPreview.js';

/** How often a seat's transcript PATH is resolved again (a rotation or a new session moves it). */
export const PATH_TTL_MS = 60_000;
/** Shown items read off the end of a chat to find its newest conversation line, widened while none qualifies. */
export const PREVIEW_WINDOWS = [60, 400, 2000] as const;
/** A log that can only be parsed whole is previewed up to this size; above it, null (see the header). */
export const PREVIEW_WHOLE_MAX_BYTES = 16 * 1024 * 1024;

export interface PreviewDeps {
  resolve: (agentId: string) => { path: string | null; sid: string | null };
  sig: (path: string) => string | null;
  /** True when this log can only be parsed whole and weighs more than PREVIEW_WHOLE_MAX_BYTES. */
  tooBig: (path: string) => boolean;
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
  tooBig: (path) => tooBigLog(path),
  now: () => Date.now(),
};

/** True when this log can only be parsed whole and weighs more than `max` bytes. */
export function tooBigLog(path: string, max = PREVIEW_WHOLE_MAX_BYTES): boolean {
  try { if (statSync(path).size <= max) return false; } catch { return false; }
  return wholeOnly(path);
}

/** Whether a log's grammar can only be parsed whole, judged once per path from its first 64 KB (the parser's own test). */
const wholeOnlyByPath = new Map<string, boolean>();
function wholeOnly(path: string): boolean {
  const known = wholeOnlyByPath.get(path);
  if (known !== undefined) return known;
  let head = '';
  try {
    const fd = openSync(path, 'r');
    try { const buf = Buffer.alloc(64 * 1024); head = buf.toString('utf8', 0, readSync(fd, buf, 0, buf.length, 0)); } finally { closeSync(fd); }
  } catch { return false; }
  const lines = head.split('\n').slice(0, -1);
  const whole = path.includes('antigravity-cli') || looksLikeGrok(lines) || looksLikeCodex(lines);
  wholeOnlyByPath.set(path, whole);
  return whole;
}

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
    e.value = deps.tooBig(e.path) ? null : previewFrom(e.path, agentId, e.sid);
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
