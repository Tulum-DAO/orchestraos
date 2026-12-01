/**
 * POST /api/client-log/:kind: a dashboard tripwire reports one small JSON note, and it lands as ONE line in the API
 * log. Nothing is stored beyond that line.
 *
 * Why: a layout fault the operator sees (the composer sitting ~190 px above the window bottom after a seat switch)
 * could not be reproduced. The dashboard fires a passive in-page tripwire with navigator.sendBeacon, which posts
 * text/plain; the body names elements and numbers only (tags, test ids, classes, pixel sizes), never text.
 *
 * Rules:
 * - Writes another site started are refused (lib/cross-site-write.ts, the same decision usage.ts uses): a beacon is
 *   a "simple" POST, so without this any page could write lines into the log.
 * - kind: lowercase letters, digits and '-', at most 40.
 * - Body: a JSON object, at most MAX_BYTES (2 KB) as received. text/plain (the beacon) or application/json.
 * - One line per kind per client per minute, and at most GLOBAL_PER_MIN lines a minute in all (a caller can vary
 *   kind or its own address; the total bounds the log regardless); the rest get 429 and write nothing.
 * - The line is `[client-log] kind=<kind> <json>`, the JSON re-serialised, so it is always one line; DEL, the C1
 *   controls and U+2028/U+2029 (which JSON.stringify leaves raw) are escaped too.
 */
import express, { Router, type NextFunction, type Request, type Response } from 'express';
import { isCrossSiteWrite, isForeignOriginWrite } from '../lib/cross-site-write.js';
import { defaultOriginAllowed } from './usage.js';

export const MAX_BYTES = 2048;
export const WINDOW_MS = 60_000;
const KIND_RE = /^[a-z0-9][a-z0-9-]{0,39}$/;
const MAX_CLIENTS = 1000;
export const GLOBAL_PER_MIN = 30;
const UNSAFE = /[\u007f-\u009f\u2028\u2029]/g;

export interface ClientLogDeps {
  log: (line: string) => void;
  now: () => number;
  originAllowed: (origin: string, req: Request) => boolean;
}

export function defaultClientLogDeps(): ClientLogDeps {
  return { log: (line) => console.log(line), now: () => Date.now(), originAllowed: defaultOriginAllowed };
}

/** Who is reporting, for the rate limit. Behind the dashboard proxy (a loopback peer) it is the LAST
 * X-Forwarded-For entry: the proxy passes the client's own header through and Tailscale Serve appends the real
 * address, so earlier entries are whatever the caller wrote (as _canonical-approvals.ts reads it). */
function clientKey(req: Request): string {
  const peer = req.socket?.remoteAddress || '';
  const peerIsLocal = peer === '127.0.0.1' || peer === '::1' || peer === '::ffff:127.0.0.1';
  const fwd = peerIsLocal ? (String(req.headers['x-forwarded-for'] || '').split(',').pop() || '').trim() : '';
  return fwd || peer;
}

export function createClientLogRouter(deps: ClientLogDeps = defaultClientLogDeps()): Router {
  const router = Router();
  const last = new Map<string, number>();
  let windowStart = 0;
  let windowCount = 0;
  // The global express.json() has already parsed an application/json body; a beacon's text/plain arrives here raw.
  const text = express.text({ type: 'text/plain', limit: MAX_BYTES });

  router.post('/client-log/:kind', (req: Request, res: Response, next: NextFunction) => {
    const site = req.headers['sec-fetch-site'];
    const origin = typeof req.headers.origin === 'string' ? req.headers.origin : undefined;
    if (isCrossSiteWrite(req.method, site) || isForeignOriginWrite(req.method, site, origin, (o) => deps.originAllowed(o, req))) {
      res.status(403).json({ ok: false, error: 'cross-site write refused' }); return;
    }
    const length = Number(req.headers['content-length'] || 0);
    if (length > MAX_BYTES) { res.status(413).json({ ok: false, error: `body over ${MAX_BYTES} bytes` }); return; }
    next();
  }, text, (req: Request, res: Response) => {
    const kind = String(req.params.kind || '');
    if (!KIND_RE.test(kind)) { res.status(400).json({ ok: false, error: 'bad kind' }); return; }
    let note: unknown = req.body;
    if (typeof note === 'string') {
      if (Buffer.byteLength(note) > MAX_BYTES) { res.status(413).json({ ok: false, error: `body over ${MAX_BYTES} bytes` }); return; }
      try { note = JSON.parse(note); } catch { res.status(400).json({ ok: false, error: 'body is not JSON' }); return; }
    }
    if (!note || typeof note !== 'object' || Array.isArray(note)) {
      res.status(400).json({ ok: false, error: 'body must be a JSON object' }); return;
    }
    const line = JSON.stringify(note).replace(UNSAFE, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, '0')}`);
    if (Buffer.byteLength(line) > MAX_BYTES) { res.status(413).json({ ok: false, error: `body over ${MAX_BYTES} bytes` }); return; }
    const key = `${kind}|${clientKey(req)}`;
    const now = deps.now();
    const prev = last.get(key);
    if (prev !== undefined && now - prev < WINDOW_MS) { res.status(429).json({ ok: false, error: 'one per minute' }); return; }
    if (now - windowStart >= WINDOW_MS) { windowStart = now; windowCount = 0; }
    if (windowCount >= GLOBAL_PER_MIN) { res.status(429).json({ ok: false, error: 'too many reports this minute' }); return; }
    if (prev === undefined && last.size >= MAX_CLIENTS) {
      for (const [k, t] of last) if (now - t >= WINDOW_MS) last.delete(k);
      // Still full: refuse the newcomer rather than wipe everyone's budget.
      if (last.size >= MAX_CLIENTS) { res.status(429).json({ ok: false, error: 'too many reporters' }); return; }
    }
    last.set(key, now);
    windowCount += 1;
    deps.log(`[client-log] kind=${kind} ${line}`);
    res.status(204).end();
  });

  // express.text's own size refusal (a body longer than its Content-Length said) as JSON, not an HTML page.
  router.use('/client-log', (err: any, _req: Request, res: Response, next: NextFunction) => {
    if (err && (err.type === 'entity.too.large' || err.status === 413)) {
      res.status(413).json({ ok: false, error: `body over ${MAX_BYTES} bytes` }); return;
    }
    next(err);
  });
  return router;
}

export default createClientLogRouter();
