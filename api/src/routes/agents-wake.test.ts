/**
 * POST /api/agents/:id/wake: opening a parked seat's chat wakes it through the same resume helper the message router
 * uses for mail. Temp data dir and a stub helper (ORCHESTRA_RESUME_HELPER): no tmux, no live state.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import type { AddressInfo } from 'node:net';
import { mkdirSync, writeFileSync, existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { testTmpDir } from '../lib/testTmp.js';
import agentsRouter, { parkedRoot, wakeArgv } from './agents.js';

const HELPER = `import json, os, sys
d = os.environ["ORCHESTRA_DIR"]
open(os.path.join(d, "calls"), "a").write(json.dumps(sys.argv[1:]) + "\\n")
root = sys.argv[2]
mode = open(os.path.join(d, "mode")).read().strip()
if mode == "fail":
    print(json.dumps({"root": root, "action": "failed", "ms": 4}))
    sys.exit(1)
if mode == "reason":
    print(json.dumps({"root": root, "action": "failed", "reason": "tmux did not answer", "ms": 0}))
    sys.exit(1)
os.remove(os.path.join(d, "state", "parked", root + ".json"))
print(json.dumps({"root": root, "action": "resumed", "ms": 2900}))
`;

function setup(mode: 'ok' | 'fail' | 'reason') {
  const d = testTmpDir('agents-wake-');
  mkdirSync(join(d, 'state', 'parked'), { recursive: true });
  writeFileSync(join(d, 'helper.py'), HELPER);
  writeFileSync(join(d, 'mode'), mode);
  const prev = { dir: process.env.ORCHESTRA_DIR, helper: process.env.ORCHESTRA_RESUME_HELPER };
  process.env.ORCHESTRA_DIR = d;
  process.env.ORCHESTRA_RESUME_HELPER = join(d, 'helper.py');
  const restore = () => {
    for (const [k, v] of [['ORCHESTRA_DIR', prev.dir], ['ORCHESTRA_RESUME_HELPER', prev.helper]] as const) {
      if (v === undefined) delete process.env[k]; else process.env[k] = v;
    }
  };
  const park = (root: string) => writeFileSync(join(d, 'state', 'parked', `${root}.json`),
    JSON.stringify({ schema: 1, root, tmux_session: root, runtime: 'claude', session_id: 'x' }));
  const calls = () => existsSync(join(d, 'calls'))
    ? readFileSync(join(d, 'calls'), 'utf8').trim().split('\n').map((l) => JSON.parse(l)) : [];
  return { d, restore, park, calls };
}

async function post(path: string) {
  const app = express();
  app.use(express.json());
  app.use('/api/agents', agentsRouter);
  const server = app.listen(0);
  const { port } = server.address() as AddressInfo;
  try {
    const r = await fetch(`http://127.0.0.1:${port}${path}`, { method: 'POST' });
    return { status: r.status, body: await r.json() as any };
  } finally { server.close(); }
}

test('opening a parked seat wakes it through the resume helper', async () => {
  const s = setup('ok');
  try {
    s.park('dev-parked');
    const r = await post('/api/agents/dev-parked/wake');
    assert.equal(r.status, 200);
    assert.equal(r.body.ok, true);
    assert.equal(r.body.action, 'resumed');
    assert.deepEqual(s.calls(), [['resume', 'dev-parked', '--why', 'dashboard']]);
  } finally { s.restore(); }
});

test('an alias id wakes its parked root', async () => {
  const s = setup('ok');
  try {
    s.park('dev-parked');
    const r = await post('/api/agents/dev-parked-g12/wake');
    assert.equal(r.status, 200);
    assert.deepEqual(s.calls(), [['resume', 'dev-parked', '--why', 'dashboard']]);
  } finally { s.restore(); }
});

test('a seat that is not parked costs no process', async () => {
  const s = setup('ok');
  try {
    const r = await post('/api/agents/dev-awake/wake');
    assert.equal(r.status, 200);
    assert.deepEqual(r.body, { ok: true, action: 'not-parked' });
    assert.deepEqual(s.calls(), []);
  } finally { s.restore(); }
});

test('a failed wake answers 502 with the helper verdict', async () => {
  const s = setup('fail');
  try {
    s.park('dev-parked');
    const r = await post('/api/agents/dev-parked/wake');
    assert.equal(r.status, 502);
    assert.equal(r.body.ok, false);
    assert.equal(r.body.action, 'failed');
    assert.equal(r.body.root, 'dev-parked');
    assert.ok(existsSync(join(s.d, 'state', 'parked', 'dev-parked.json')));
    // No reason from the helper: plain words, never execFile's "Command failed: python3 /path/... resume ..." line.
    assert.equal(r.body.error, 'the seat did not come back up');
  } finally { s.restore(); }
});

test("a failed wake says the helper's own reason", async () => {
  const s = setup('reason');
  try {
    s.park('dev-parked');
    const r = await post('/api/agents/dev-parked/wake');
    assert.equal(r.status, 502);
    assert.equal(r.body.action, 'failed');
    assert.equal(r.body.error, 'tmux did not answer');
  } finally { s.restore(); }
});

test('an unsafe id never reaches the file system or the helper', () => {
  for (const id of ['../x', 'a b', '', '.hidden/../x', 42]) assert.equal(parkedRoot(id, '/nonexistent'), null);
  assert.deepEqual(wakeArgv('dev-x').slice(1), ['resume', 'dev-x', '--why', 'dashboard']);
});
