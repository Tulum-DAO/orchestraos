/**
 * /api/away + /api/presence: the web dashboard's path to the away card (RFC 0002). Pure over an injected
 * fetch; nothing here opens a socket to a real gateway.
 * Run: npx tsx --test src/routes/away.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import http from 'node:http';
import { createAwayRouter, type AwayDeps } from './away.js';

type Call = { url: string; init: RequestInit };

function makeDeps(over: Partial<AwayDeps> = {}): AwayDeps & { calls: Call[] } {
  const calls: Call[] = [];
  const deps: any = {
    token: () => 'test-token',
    gatewayUrl: () => 'http://gw.test',
    fetchJson: async (url: string, init: RequestInit) => { calls.push({ url, init }); return { status: 200, body: { ok: true } }; },
    ...over,
  };
  deps.calls = calls;
  return deps;
}

async function req(deps: AwayDeps, method: string, path: string, body?: unknown) {
  const app = express();
  app.use(express.json());
  app.use('/api', createAwayRouter(deps));
  const server = app.listen(0);
  const port = (server.address() as any).port;
  try {
    return await new Promise<{ status: number; json: any }>((resolve, reject) => {
      const data = body === undefined ? undefined : JSON.stringify(body);
      const r = http.request({ host: '127.0.0.1', port, path, method,
        headers: data ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } : {} }, (res) => {
        let out = '';
        res.on('data', (c) => (out += c));
        res.on('end', () => resolve({ status: res.statusCode || 0, json: JSON.parse(out || '{}') }));
      });
      r.on('error', reject);
      if (data) r.write(data);
      r.end();
    });
  } finally {
    server.close();
  }
}

test('GET /api/away forwards the anchor with the gateway bearer', async () => {
  const deps = makeDeps();
  const r = await req(deps, 'GET', '/api/away?anchor=screen');
  assert.equal(r.status, 200);
  assert.equal(deps.calls[0].url, 'http://gw.test/away?anchor=screen');
  assert.equal((deps.calls[0].init.headers as any).Authorization, 'Bearer test-token');
});

test('GET /api/away refuses an unknown anchor without calling the gateway', async () => {
  const deps = makeDeps();
  const r = await req(deps, 'GET', '/api/away?anchor=../../x');
  assert.equal(r.status, 400);
  assert.equal(deps.calls.length, 0);
});

test('POST /api/presence forwards only foreground/web/client_id/label: never viewing', async () => {
  const deps = makeDeps();
  await req(deps, 'POST', '/api/presence', { client_id: 'c-1', label: 'Chrome on macOS', viewing: 'gm', surface: 'phone' });
  const sent = JSON.parse(String(deps.calls[0].init.body));
  assert.deepEqual(sent, { foreground: true, surface: 'web', client_id: 'c-1', label: 'Chrome on macOS' });
});

test('upstream status passes through; no token is a 502', async () => {
  const notFound = makeDeps({ fetchJson: async () => ({ status: 404, body: { ok: false } }) });
  assert.equal((await req(notFound, 'GET', '/api/away')).status, 404);
  const noTok = makeDeps({ token: () => '' });
  assert.equal((await req(noTok, 'GET', '/api/away')).status, 502);
  assert.equal(noTok.calls.length, 0);
});

test('GET /api/away?agent= forwards one agent\'s card; without it the fleet card is asked exactly as before', async () => {
  const deps = makeDeps();
  await req(deps, 'GET', '/api/away?agent=pm-intentmagic');
  assert.equal(deps.calls[0].url, 'http://gw.test/away?anchor=action&agent=pm-intentmagic');
  await req(deps, 'GET', '/api/away');
  assert.equal(deps.calls[1].url, 'http://gw.test/away?anchor=action');
});

test('GET /api/away refuses an agent that is not an agent id, without calling the gateway', async () => {
  const deps = makeDeps();
  for (const bad of ['../x', 'a%26anchor%3Dscreen', '', '-lead']) {
    const r = await req(deps, 'GET', `/api/away?agent=${bad}`);
    assert.equal(r.status, 400, bad);
  }
  const twice = await req(deps, 'GET', '/api/away?agent=a&agent=b');
  assert.equal(twice.status, 400, 'two agents');
  assert.equal(deps.calls.length, 0);
});

// ---- Shaw rule 2 (12-02, gm msg_c42ae0dc): what happened since he last LOOKED -----------------------------

const SINCE = '2026-12-02T21:00:00Z';
const gmCard = (extra: Record<string, unknown> = {}) => ({
  ok: true, show: true, away_for_s: 3600, anchor: { at: '2026-12-02T16:42:00Z', said: 'gm, fix it' },
  moved: [{ kind: 'card', text: 'gm asks: ship it?' }], moved_count: 1,
  cards: [{ id: 'apr_1', title: 'ship it?', state: 'waiting', at: '2026-12-02T21:30:00Z' }],
  summary: { text: 'Nothing moved since then.', source: 'rules' }, ...extra,
});

test('3 gm replies and 1 card after since: the replies are listed and it never says "Nothing moved"', async () => {
  const asked: any[] = [];
  const deps = makeDeps({
    fetchJson: async (url: string) => { asked.push(url); return { status: 200, body: gmCard() }; },
    replies: async (agent: string, sinceMs: number) => {
      asked.push([agent, sinceMs]);
      return { partial: false, replies: [
        { ts: '2026-12-02T21:10:00Z', text: '**#802 is live.** The strip no longer lists rotations.' },
        { ts: '2026-12-02T21:20:00Z', text: 'Merged #806. Proof: [PR 806](https://github.com/o/r/pull/806).' },
        { ts: '2026-12-02T21:40:00Z', text: 'Card filed; see https://example.test/away?x=1.' },
      ] };
    },
  } as any);
  const r = await req(deps, 'GET', `/api/away?agent=gm&since=${encodeURIComponent(SINCE)}`);
  assert.equal(r.status, 200);
  assert.equal(asked[0], `http://gw.test/away?anchor=action&agent=gm&since=${encodeURIComponent(SINCE)}`);
  assert.deepEqual(asked[1], ['gm', Date.parse(SINCE)]);
  assert.equal(r.json.replies_count, 3);
  assert.deepEqual(r.json.replies.map((x: any) => x.one_line), [
    'Card filed; see https://example.test/away?x=1.', 'Merged #806. Proof: PR 806.', '#802 is live. The strip no longer lists rotations.']);
  assert.deepEqual(r.json.deliverables, [
    { title: 'example.test/away?x=1', url: 'https://example.test/away?x=1' },
    { title: 'PR 806', url: 'https://github.com/o/r/pull/806' }]);
  assert.equal(r.json.in_short, 'Since you last looked: 3 replies, 1 card waiting on you and 2 links.');
  assert.equal(r.json.summary.text, r.json.in_short);
  assert.doesNotMatch(JSON.stringify(r.json), /Nothing moved/);
});

test('a one-line keeps issue numbers and snake_case; drops heading, quote and list marks', async () => {
  const { oneLine } = await import('./away.js');
  assert.equal(oneLine('## Done: #803 adds away_for_s'), 'Done: #803 adds away_for_s');
  assert.equal(oneLine('> - **Live:** `show` is true'), 'Live: show is true');
  assert.equal(oneLine('```\ncode\n```'), 'code');
  assert.equal(oneLine('x'.repeat(200)).length, 140);
});

test('without since the replies count from the anchor (your last message); a bad since is refused', async () => {
  const seen: number[] = [];
  const deps = makeDeps({
    fetchJson: async () => ({ status: 200, body: gmCard() }),
    replies: async (_a: string, s: number) => { seen.push(s); return { partial: false, replies: [] }; },
  } as any);
  await req(deps, 'GET', '/api/away?agent=gm');
  assert.deepEqual(seen, [Date.parse('2026-12-02T16:42:00Z')]);
  for (const bad of ['yesterday', 'x'.repeat(70)]) {
    const r = await req(deps, 'GET', `/api/away?agent=gm&since=${bad}`);
    assert.equal(r.status, 400, bad);
  }
  const twice = await req(deps, 'GET', `/api/away?agent=gm&since=${SINCE}&since=${SINCE}`);
  assert.equal(twice.status, 400);
});

test('nothing landed: "Nothing moved"; held back (show false): no replies read, nothing added', async () => {
  let calls = 0;
  const quiet = makeDeps({
    fetchJson: async () => ({ status: 200, body: gmCard({ moved: [], moved_count: 0, cards: [] }) }),
    replies: async () => { calls++; return { partial: false, replies: [] }; },
  } as any);
  const q = await req(quiet, 'GET', '/api/away?agent=gm');
  assert.equal(q.json.in_short, 'Nothing moved since then.');
  assert.equal(q.json.summary.text, 'Nothing moved since then.');
  const held = makeDeps({
    fetchJson: async () => ({ status: 200, body: gmCard({ show: false, moved: [], cards: [], summary: null }) }),
    replies: async () => { calls++; return { partial: false, replies: [{ ts: '2026-12-02T21:10:00Z', text: 'x' }] }; },
  } as any);
  const h = await req(held, 'GET', '/api/away?agent=gm');
  assert.equal(calls, 1);
  assert.deepEqual([h.json.replies, h.json.deliverables, h.json.in_short, h.json.summary], [[], [], null, null]);
});

test('the fleet card reads no chat; a gateway error passes through untouched', async () => {
  let calls = 0;
  const fleet = makeDeps({
    fetchJson: async () => ({ status: 200, body: gmCard() }),
    replies: async () => { calls++; return { partial: false, replies: [] }; },
  } as any);
  const f = await req(fleet, 'GET', '/api/away');
  assert.equal(calls, 0);
  assert.equal(f.json.in_short, 'Since you last looked: 1 card waiting on you.');
  const err = makeDeps({ fetchJson: async () => ({ status: 400, body: { ok: false, error: 'since must be an ISO 8601 time' } }) } as any);
  const e = await req(err, 'GET', '/api/away?agent=gm');
  assert.deepEqual([e.status, e.json], [400, { ok: false, error: 'since must be an ISO 8601 time' }]);
});

test('replies are capped at the newest 20 and the count keeps the total', async () => {
  const many = Array.from({ length: 25 }, (_, i) => ({ ts: `2026-12-02T21:${String(10 + i).padStart(2, '0')}:00Z`, text: `reply ${i}` }));
  const deps = makeDeps({
    fetchJson: async () => ({ status: 200, body: gmCard() }),
    replies: async () => ({ partial: true, replies: many }),
  } as any);
  const r = await req(deps, 'GET', '/api/away?agent=gm');
  assert.equal(r.json.replies.length, 20);
  assert.equal(r.json.replies[0].one_line, 'reply 24');
  assert.equal(r.json.replies_count, 25);
  assert.equal(r.json.replies_partial, true);
});

test('a secret in a reply never reaches the card, in the line or as a link', async () => {
  const key = 'sk-ant-api03-' + 'A'.repeat(90);
  const deps = makeDeps({
    fetchJson: async () => ({ status: 200, body: gmCard() }),
    replies: async () => ({ partial: false, replies: [{ ts: '2026-12-02T21:10:00Z', text: `key is ${key} see https://x.test/?k=${key}` }] }),
  } as any);
  const r = await req(deps, 'GET', '/api/away?agent=gm');
  assert.doesNotMatch(JSON.stringify(r.json), /sk-ant-api03-A{20}/);
});
