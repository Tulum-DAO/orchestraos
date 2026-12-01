/**
 * A menu answered from one page unlocks every open page: once the gateway accepts a pick, GET /api/status/stream
 * carries `event: menu` {seat, session, has_pending_menu: false, ts} to every client, instead of the other tabs
 * and devices waiting for their next /api/agents poll (avatar-dev msg_2ca53876).
 * Run: npx tsx --test src/services/status-stream.menu.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { join } from 'node:path';
import { writeFileSync } from 'node:fs';
import type { Request, Response } from 'express';

const dir = testTmpDir('status-menu-');
process.env.REALTIME_STATUS_FILE = join(dir, 'status.json');
writeFileSync(join(dir, 'token'), 'tok-value');
process.env.WATCH_GATEWAY_TOKEN_FILE = join(dir, 'token');
const { addStatusSSEClient, broadcastMenuAnswered } = await import('./status-stream.js');
const { menuAnswered, handleAgentKey } = await import('../routes/agents.js');

function client() {
  const frames: string[] = [];
  const handlers: Record<string, () => void> = {};
  const res = { write: (s: string) => { frames.push(s); return true; }, on: (ev: string, fn: () => void) => { handlers[ev] = fn; return res; } } as unknown as Response;
  addStatusSSEClient(res);
  return { frames, close: () => handlers.close() };
}

test('an answered menu is one `event: menu` frame to every client', () => {
  const a = client();
  const b = client();
  broadcastMenuAnswered('intentmagic-draft-lock', 'intentmagic-draft-lock-g4');
  for (const c of [a, b]) {
    const f = c.frames.filter((x) => x.startsWith('event: menu\n'));
    assert.equal(f.length, 1);
    const d = JSON.parse(/^data: (.*)$/m.exec(f[0])![1]);
    assert.equal(d.seat, 'intentmagic-draft-lock');
    assert.equal(d.session, 'intentmagic-draft-lock-g4');
    assert.equal(d.has_pending_menu, false);
    assert.equal(typeof d.ts, 'number');
  }
  a.close(); b.close();
});

test('only a pick the gateway accepted and sent counts as answered', () => {
  assert.equal(menuAnswered(200, { ok: true, sent: '1' }), true);
  assert.equal(menuAnswered(200, { ok: true, dismissed: true }), true);
  assert.equal(menuAnswered(200, { ok: true, armed: true, multipart: true }), true);
  // Nothing reached the pane: a dry run, the confirm step, a menu already gone, a refusal, a gateway error.
  assert.equal(menuAnswered(200, { ok: true, armed: false }), false);
  assert.equal(menuAnswered(428, { ok: false, needs_confirm: true }), false);
  assert.equal(menuAnswered(409, { ok: false, reason: 'menu_gone' }), false);
  assert.equal(menuAnswered(403, { ok: false }), false);
  assert.equal(menuAnswered(502, { ok: false, error: 'tmux send-keys failed' }), false);
  assert.equal(menuAnswered(200, {}), false);
  assert.equal(menuAnswered(200, null), false);
});

async function pick(gateway: { status: number; body: unknown }, body: Record<string, unknown>) {
  const realFetch = globalThis.fetch;
  globalThis.fetch = (async () => new Response(JSON.stringify(gateway.body), { status: gateway.status })) as any;
  const c = client();
  const out: { status?: number } = {};
  const res = { status(code: number) { out.status = code; return res; }, json() { return res; } } as unknown as Response;
  try {
    await handleAgentKey({ params: { id: 'unregistered:lab-seat' }, body } as unknown as Request, res);
  } finally {
    globalThis.fetch = realFetch;
    c.close();
  }
  return { status: out.status, menu: c.frames.filter((x) => x.startsWith('event: menu\n')) };
}

test('POST /:id/agent-key: an accepted pick goes out on the stream, after the answer', async () => {
  const r = await pick({ status: 200, body: { ok: true, sent: '1' } }, { key: '1', confirm: true });
  assert.equal(r.status, 200);
  assert.equal(r.menu.length, 1);
  const d = JSON.parse(/^data: (.*)$/m.exec(r.menu[0])![1]);
  assert.equal(d.session, 'lab-seat');
  assert.equal(d.has_pending_menu, false);
});

test('POST /:id/agent-key: the confirm step and a gone menu send nothing on the stream', async () => {
  assert.equal((await pick({ status: 428, body: { ok: false, needs_confirm: true } }, { key: '1' })).menu.length, 0);
  assert.equal((await pick({ status: 409, body: { ok: false, reason: 'menu_gone' } }, { key: '1', confirm: true })).menu.length, 0);
});
