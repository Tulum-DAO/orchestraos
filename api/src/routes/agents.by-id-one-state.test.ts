/**
 * GET /api/agents/:id reads ONE seat's state, not every state file (gm msg_94c04146, 2026-12-05).
 *
 * Each identity projection rewrites every state/agents/*.json, so the next getAllAgentStates() re-parses the
 * whole directory (2,000+ files, ~2 s cold on the live host). A spawn's own verify probe hit exactly that read:
 * the new seat was in the registry 0.3 s after its identity write, but GET /:id took seconds to answer.
 *
 * Run: npx tsx --test src/routes/agents.by-id-one-state.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import type { AddressInfo } from 'node:net';
import fs, { mkdirSync, writeFileSync } from 'fs';
import { join } from 'path';

const orch = testTmpDir('agents-by-id-');
mkdirSync(join(orch, 'state', 'agents'), { recursive: true });
writeFileSync(join(orch, 'registry.json'), JSON.stringify({ agents: { 'seat-a': { tmux_session: 'seat-a' }, other: {} } }));
writeFileSync(join(orch, 'state', 'seat-a.json'), JSON.stringify({ base_only: 1, both: 'base' }));
writeFileSync(join(orch, 'state', 'agents', 'seat-a.json'), JSON.stringify({ both: 'overlay' }));
writeFileSync(join(orch, 'state', 'other.json'), JSON.stringify({ other_key: 1 }));
process.env.ORCHESTRA_DIR = orch;

test('GET /:id merges the seat state as before and never lists the state directories', async () => {
  const { default: agentsRouter } = await import('./agents.js');
  const app = express();
  app.use('/api/agents', agentsRouter);
  const server = app.listen(0);
  const { port } = server.address() as AddressInfo;
  const listed: string[] = [];
  const real = fs.readdirSync;
  (fs as { readdirSync: unknown }).readdirSync = ((p: fs.PathLike, ...rest: unknown[]) => {
    listed.push(String(p));
    return (real as (...a: unknown[]) => unknown)(p, ...rest);
  }) as typeof fs.readdirSync;
  try {
    const r = await fetch(`http://127.0.0.1:${port}/api/agents/seat-a`);
    assert.equal(r.status, 200);
    const body = await r.json() as Record<string, unknown>;
    assert.equal(body.base_only, 1);
    assert.equal(body.both, 'overlay', 'state/agents/<id>.json still overlays state/<id>.json');
    assert.equal(body.other_key, undefined);
    const stateDirs = [join(orch, 'state'), join(orch, 'state', 'agents')];
    assert.deepEqual(listed.filter((p) => stateDirs.includes(p)), [], 'the per-id route walked the state directory');
  } finally {
    (fs as { readdirSync: unknown }).readdirSync = real;
    server.close();
  }
});
