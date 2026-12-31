/**
 * /uploads/<name>?thumb=1 (lib/upload-thumb.ts): the web's photo tiles ask for a thumbnail; the API hands back the
 * gateway's #997 JPEG for a file it would serve anyway, and otherwise lets the full file through (never a broken tile).
 *
 * Run: npx tsx --test src/lib/upload-thumb.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { writeFileSync } from 'fs';
import { join } from 'path';
import { uploadThumb, type ThumbDeps } from './upload-thumb.js';
import { testTmpDir } from './testTmp.js';

const dir = testTmpDir('upload-thumb-');
writeFileSync(join(dir, '1798672589_vql5sh.jpg'), 'full image bytes');
const JPEG = Buffer.from([0xff, 0xd8, 0xff, 0xe0, 1, 2, 3]);

type Reply = { status: number; type?: string; body?: Buffer } | Error;

function deps(reply: Reply, token = 'tok'): ThumbDeps & { calls: string[] } {
  const calls: string[] = [];
  return {
    calls,
    dir: () => dir,
    token: () => token,
    base: () => 'http://gw.example',
    get: async (url, t) => {
      calls.push(`${url} ${t}`);
      if (reply instanceof Error) throw reply;
      return { status: reply.status, type: reply.type ?? 'image/jpeg', body: reply.body ?? JPEG };
    },
  };
}

function run(handler: ReturnType<typeof uploadThumb>, path: string, query: Record<string, string>, method = 'GET') {
  const out: { status?: number; headers: Record<string, string>; body?: Buffer; nexted: boolean } = { headers: {}, nexted: false };
  const req: any = { method, path, query };
  const res: any = {
    status(n: number) { out.status = n; return res; },
    setHeader(k: string, v: string) { out.headers[k.toLowerCase()] = v; },
    end(b?: Buffer) { out.body = b; },
  };
  return new Promise<typeof out>((resolve) => {
    res.end = (b?: Buffer) => { out.body = b; resolve(out); };
    Promise.resolve(handler(req, res, () => { out.nexted = true; resolve(out); }));
  });
}

test('a thumb request for an upload is served the gateway JPEG', async () => {
  const d = deps({ status: 200 });
  const r = await run(uploadThumb(d), '/1798672589_vql5sh.jpg', { thumb: '1' });
  assert.equal(r.nexted, false);
  assert.equal(r.status, 200);
  assert.equal(r.headers['content-type'], 'image/jpeg');
  assert.equal(r.headers['x-content-type-options'], 'nosniff');
  assert.match(r.headers['cache-control'], /private/);
  assert.deepEqual(r.body, JPEG);
  assert.deepEqual(d.calls, ['http://gw.example/upload/1798672589_vql5sh.jpg?thumb=1 tok']);
});

test('HEAD gets the headers without a body', async () => {
  const r = await run(uploadThumb(deps({ status: 200 })), '/1798672589_vql5sh.jpg', { thumb: '1' }, 'HEAD');
  assert.equal(r.status, 200);
  assert.equal(r.body, undefined);
});

test('no thumbnail (gateway 404), a gateway error or a non-JPEG answer serves the full file', async () => {
  for (const reply of [{ status: 404 }, new Error('down'), { status: 200, type: 'text/html' },
                       { status: 200, body: Buffer.from('<html>') }] as Reply[]) {
    const r = await run(uploadThumb(deps(reply)), '/1798672589_vql5sh.jpg', { thumb: '1' });
    assert.equal(r.nexted, true, JSON.stringify(reply instanceof Error ? reply.message : reply));
  }
});

test('without thumb=1 nothing is asked of the gateway', async () => {
  for (const q of [{}, { thumb: '0' }, { thumb: 'yes' }] as Record<string, string>[]) {
    const d = deps({ status: 200 });
    const r = await run(uploadThumb(d), '/1798672589_vql5sh.jpg', q);
    assert.equal(r.nexted, true);
    assert.deepEqual(d.calls, []);
  }
});

test('only a file the API would serve itself is forwarded: no missing file, no path, no odd name', async () => {
  for (const p of ['/1798000000_missing.jpg', '/../watch-gateway-token', '/sub/1798672589_vql5sh.jpg', '/.hidden',
                   '/%2e%2e%2fwatch-gateway-token', '/']) {
    const d = deps({ status: 200 });
    const r = await run(uploadThumb(d), p, { thumb: '1' });
    assert.equal(r.nexted, true, p);
    assert.deepEqual(d.calls, [], p);
  }
});

test('a POST is never a thumb request', async () => {
  const d = deps({ status: 200 });
  const r = await run(uploadThumb(d), '/1798672589_vql5sh.jpg', { thumb: '1' }, 'POST');
  assert.equal(r.nexted, true);
  assert.deepEqual(d.calls, []);
});

test('no gateway token: the full file, and nothing is sent', async () => {
  const d = deps({ status: 200 }, '');
  const r = await run(uploadThumb(d), '/1798672589_vql5sh.jpg', { thumb: '1' });
  assert.equal(r.nexted, true);
  assert.deepEqual(d.calls, []);
});

test('server.ts mounts the thumb handler on /uploads, after the nosniff guard and before the static files', async () => {
  const { readFileSync } = await import('fs');
  const src = readFileSync(new URL('../server.ts', import.meta.url), 'utf-8');
  const at = src.indexOf("app.use('/uploads'");
  assert.ok(at > 0);
  const block = src.slice(at, src.indexOf('state\', \'uploads\')));', at + 1));
  const guard = block.indexOf('FORCE_DOWNLOAD_EXTS'), thumb = block.indexOf('uploadThumb('), stat = block.indexOf('express.static(');
  assert.ok(guard > 0 && thumb > guard && stat > thumb, 'order: nosniff guard -> uploadThumb -> express.static');
});
