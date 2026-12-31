// /uploads/<name>?thumb=1: the web's photo tiles ask for a thumbnail. The gateway makes them (#997: a JPEG, long edge
// <= 400 px, no EXIF, cached in state/upload-thumbs/); the API used to ignore the query and send the full file. This
// handler sits in front of express.static on /uploads: for a file the API would serve anyway, it hands back the
// gateway's JPEG. Anything else (no thumb=1, a name outside the upload pattern, a missing file, no token, a gateway
// 404/error/timeout, an answer that is not a JPEG) falls through to the full file, so a tile never breaks.
import type { NextFunction, Request, Response } from 'express';
import { existsSync } from 'fs';
import { join } from 'path';
import { readGatewayToken } from './gateway-token.js';
import { gatewayUrl } from './gateway-url.js';

// The gateway's own upload name rule (watch_gateway.py _UPLOAD_NAME_RE): <ts>_<id>.<ext>, no path, no dot first.
const UPLOAD_NAME = /^[0-9]{1,12}_[a-z0-9]{1,16}\.[a-z0-9]{1,8}$/i;
const TIMEOUT_MS = 15000;

export interface ThumbDeps {
  dir: () => string;
  token: () => string;
  base: () => string;
  get: (url: string, token: string) => Promise<{ status: number; type: string; body: Buffer }>;
}

export function uploadThumb(deps: ThumbDeps) {
  return async (req: Request, res: Response, next: NextFunction): Promise<void> => {
    if ((req.method !== 'GET' && req.method !== 'HEAD') || req.query.thumb !== '1') return next();
    const name = req.path.startsWith('/') ? req.path.slice(1) : '';
    if (!UPLOAD_NAME.test(name) || !existsSync(join(deps.dir(), name))) return next();
    const token = deps.token();
    if (!token) return next();
    try {
      const r = await deps.get(`${deps.base()}/upload/${encodeURIComponent(name)}?thumb=1`, token);
      const jpeg = r.body.length > 3 && r.body[0] === 0xff && r.body[1] === 0xd8 && r.body[2] === 0xff;
      if (r.status !== 200 || !r.type.startsWith('image/jpeg') || !jpeg) return next();
      res.setHeader('Content-Type', 'image/jpeg');
      res.setHeader('Content-Length', String(r.body.length));
      res.setHeader('X-Content-Type-Options', 'nosniff');
      res.setHeader('Cache-Control', 'private, max-age=86400');
      res.status(200);
      res.end(req.method === 'HEAD' ? undefined : r.body);
    } catch {
      next();
    }
  };
}

export function defaultThumbDeps(uploadsDir: string): ThumbDeps {
  return {
    dir: () => uploadsDir,
    token: readGatewayToken,
    base: () => gatewayUrl(),
    get: async (url, token) => {
      const resp = await fetch(url, { headers: { Authorization: `Bearer ${token}` }, signal: AbortSignal.timeout(TIMEOUT_MS) });
      return { status: resp.status, type: resp.headers.get('content-type') || '', body: Buffer.from(await resp.arrayBuffer()) };
    },
  };
}
