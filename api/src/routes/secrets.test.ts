/**
 * The secure form's submit route: only the operator, the value never in a log, a response or an error, and the
 * route answers its own parse failures (the global JSON parser would quote the body into api.log).
 *
 * Run: npx tsx --test src/routes/secrets.test.ts   (from api/)
 */
import { testTmpDir } from '../lib/testTmp.js';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import express from 'express';
import type { AddressInfo } from 'node:net';
import { execFileSync } from 'node:child_process';
import { readFileSync, statSync, mkdirSync, readdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import Database from 'better-sqlite3';
import { createSecretsRouter, runSecretStore, parseSubmitBody, SECRET_STORE_TIMEOUT_MS, type SecretsDeps } from './secrets.js';

const SENTINEL = 'SENTINEL-7f3a9c-do-not-log';
const ADMIN = { username: 'operator', role: 'admin', allowedAgents: '*', clientScope: null, trusted: true } as any;
const AGENT = { username: 'dev-demo', role: 'agent', allowedAgents: ['dev-demo'], clientScope: null, trusted: true } as any;

/** Every console line written while `fn` runs (the API's log is its stdout/stderr). */
async function captureConsole(fn: () => Promise<void>): Promise<string> {
  const lines: string[] = [];
  const orig = { log: console.log, error: console.error, warn: console.warn, info: console.info };
  for (const k of Object.keys(orig) as (keyof typeof orig)[]) console[k] = (...a: unknown[]) => { lines.push(a.map(String).join(' ')); };
  const origStderr = process.stderr.write.bind(process.stderr);
  (process.stderr as any).write = (chunk: unknown, ...rest: unknown[]) => { lines.push(String(chunk)); return true; };
  try { await fn(); } finally { Object.assign(console, orig); (process.stderr as any).write = origStderr; }
  return lines.join('\n');
}

/** The route as server.ts mounts it: BEFORE the global express.json. */
async function withApp(deps: Partial<SecretsDeps>, fn: (post: (path: string, body: string, type?: string) =>
  Promise<{ status: number; text: string }>) => Promise<void>, mountAfterJson = false) {
  // As the live API runs: NODE_ENV unset, so Express's default error handler prints (the test runner sets 'test',
  // which silences it and would hide exactly the leak these tests look for).
  const env = process.env.NODE_ENV;
  delete process.env.NODE_ENV;
  const app = express();
  if (env !== undefined) process.env.NODE_ENV = env;
  const router = createSecretsRouter({ principal: () => ADMIN, installRole: () => 'admin',
    runStore: async () => ({ status: 200, body: { name: 'X', stored: ['X'], bytes: [1] } }), log: (l) => console.log(l), ...deps });
  if (mountAfterJson) app.use(express.json({ limit: '10mb' }));
  app.use('/api/secrets', router);
  if (!mountAfterJson) app.use(express.json({ limit: '10mb' }));
  const server = app.listen(0);
  const base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  try {
    await fn(async (path, body, type = 'application/json') => {
      const r = await fetch(base + path, { method: 'POST', headers: { 'content-type': type }, body });
      return { status: r.status, text: await r.text() };
    });
  } finally { server.close(); }
}

test('the body parser takes exactly {fields: {name: non-empty string}} and nothing else', () => {
  assert.deepEqual(parseSubmitBody(Buffer.from('{"fields":{"value":"x"}}')), { fields: { value: 'x' } });
  for (const bad of ['', 'nope', '[]', '{"fields":[]}', '{"fields":{}}', '{"fields":{"Value":"x"}}', '{"fields":{"v":1}}',
    '{"fields":{"v":""}}', '{"fields":{"a":"1","b":"1","c":"1","d":"1","e":"1"}}']) {
    assert.ok('error' in parseSubmitBody(Buffer.from(bad)), bad);
  }
});

test('no identity, an agent, a scoped user or a non-admin install role is refused before the body is read', async () => {
  let calls = 0;
  const runStore = async () => { calls++; return { status: 200, body: {} }; };
  for (const [p, role, want] of [[null, 'admin', 401], [AGENT, 'admin', 403], [{ ...ADMIN, clientScope: 'acme' }, 'admin', 403],
    [{ ...ADMIN, allowedAgents: ['x'] }, 'admin', 403], [ADMIN, 'member', 403]] as const) {
    await withApp({ principal: () => p as any, installRole: () => role, runStore }, async (post) => {
      const r = await post('/api/secrets/apr_abc_1/submit', JSON.stringify({ fields: { value: SENTINEL } }));
      assert.equal(r.status, want);
      assert.ok(!r.text.includes(SENTINEL));
    });
  }
  assert.equal(calls, 0);
});

test('a malformed, too-big or wrong body is refused with a fixed code and the value appears in no log or response', async () => {
  const out = await captureConsole(async () => {
    await withApp({}, async (post) => {
      for (const [body, want] of [
        ['{"fields":{"value":' + SENTINEL + '}}', 400], [SENTINEL, 400], ['"' + SENTINEL, 400],
        [JSON.stringify({ fields: { value: SENTINEL, Bad: SENTINEL } }), 400],
        [JSON.stringify({ fields: { value: SENTINEL + 'x'.repeat(70 * 1024) } }), 413],
      ] as const) {
        const r = await post('/api/secrets/apr_abc_1/submit', body);
        assert.equal(r.status, want, body.slice(0, 40));
        assert.ok(!r.text.includes(SENTINEL), 'response carries the value');
      }
      await new Promise((res) => setTimeout(res, 50));   // catch a late default-handler line too
    });
  });
  assert.ok(out.includes('[secret-submit'), 'the route logs its own line');
  assert.ok(!out.includes(SENTINEL), `log carries the value:\n${out}`);
});

test('the threat is real: without this route, the global JSON parser + the default handler print the body; mounted before it (as server.ts does), nothing does', async () => {
  const env = process.env.NODE_ENV;
  delete process.env.NODE_ENV;                 // as the live API runs
  const bare = express();
  if (env !== undefined) process.env.NODE_ENV = env;
  bare.use(express.json({ limit: '10mb' }));
  bare.post('/x', (_q, r) => { r.json({}); });
  const server = bare.listen(0);
  let leakedBody = '';
  const control = await captureConsole(async () => {
    const r = await fetch(`http://127.0.0.1:${(server.address() as AddressInfo).port}/x`,
      { method: 'POST', headers: { 'content-type': 'application/json' }, body: '{"fields":{"value":' + SENTINEL + '}}' });
    leakedBody = await r.text();
    await new Promise((res) => setTimeout(res, 50));   // the default handler logs on a later tick
  });
  server.close();
  assert.ok(control.includes('SENTINEL') || leakedBody.includes('SENTINEL'), 'the control: the default handler quotes the body');
  // Mounted AFTER express.json, the global parser fails first and the default handler answers: the value is back
  // in the response (and, with NODE_ENV unset, the log). Mounted before, as server.ts does, it is nowhere.
  let afterText = '';
  await captureConsole(async () => {
    await withApp({}, async (post) => {
      afterText = (await post('/api/secrets/apr_abc_1/submit', '{"fields":{"value":' + SENTINEL + '}}')).text;
      await new Promise((res) => setTimeout(res, 50));
    }, true);
  });
  assert.ok(afterText.includes('SENTINEL'), 'the control: mounted after the global parser, the value leaks');
  const out = await captureConsole(async () => {
    await withApp({}, async (post) => {
      const r = await post('/api/secrets/apr_abc_1/submit', '{"fields":{"value":' + SENTINEL + '}}');
      assert.equal(r.status, 400);
      assert.ok(!r.text.includes('SENTINEL'));
      await new Promise((res) => setTimeout(res, 50));
    });
  });
  assert.ok(!out.includes('SENTINEL'), 'mounted before express.json, the log carries the value:\n' + out.slice(0, 600));
});

test('the value goes to the store on stdin only, and the 200 answers with the name, never the value', async () => {
  let input = '';
  let args: string[] = [];
  const out = await captureConsole(async () => {
    await withApp({ runStore: async (id, by, inp) => { input = inp; args = [id, by];
      return { status: 200, body: { ok: true, name: 'GHL_PASSWORD', stored: ['GHL_PASSWORD'], bytes: [SENTINEL.length], fp: 'abc' } }; } },
    async (post) => {
      const r = await post('/api/secrets/apr_abc_1/submit', JSON.stringify({ fields: { value: SENTINEL } }));
      assert.equal(r.status, 200);
      assert.deepEqual(JSON.parse(r.text), { status: 'stored', id: 'apr_abc_1', name: 'GHL_PASSWORD', stored: ['GHL_PASSWORD'], bytes: [SENTINEL.length] });
    });
  });
  assert.deepEqual(JSON.parse(input), { fields: { value: SENTINEL } });
  assert.deepEqual(args, ['apr_abc_1', 'operator']);
  assert.match(out, /card=apr_abc_1 fields=value bytes=26 result=stored/);
  assert.ok(!out.includes(SENTINEL));
});

test('end to end with the real store: 0600 file, answered card, no value in the db, the audit or the log', async () => {
  const dir = testTmpDir('secret-form-');
  mkdirSync(join(dir, 'state'), { recursive: true });
  const db = join(dir, 'state', 'tasks.db');
  const env = { ...process.env, ORCHESTRA_DIR: dir, APPROVAL_DB_PATH: db, APPROVAL_DDL_ARMED: 'all',
    NTFY_TOKEN_FILE: join(dir, 'no-token'), HOME: dir };
  const scripts = join(process.cwd(), '..', 'scripts');
  const rid = execFileSync('python3', ['-c', `import sys; sys.path.insert(0, ${JSON.stringify(scripts)}); import secret_store as s; ` +
    `st = s._store(); st.migrate(); print(s.request("seat-a", "GHL_PASSWORD", "password", "Sign in", "login", store=st))`],
    { env, encoding: 'utf8' }).trim();
  const saved = { ...process.env };
  Object.assign(process.env, env);
  let log = '';
  try {
    log = await captureConsole(async () => {
      await withApp({ runStore: runSecretStore }, async (post) => {
        const r = await post(`/api/secrets/${rid}/submit`, JSON.stringify({ fields: { value: SENTINEL } }));
        assert.equal(r.status, 200, r.text);
        assert.ok(!r.text.includes(SENTINEL));
        const again = await post(`/api/secrets/${rid}/submit`, JSON.stringify({ fields: { value: SENTINEL } }));
        assert.equal(again.status, 409);
        assert.ok(!again.text.includes(SENTINEL));
      });
    });
  } finally { process.env = saved; }
  const f = join(dir, 'state', 'secrets', 'seat-a', 'GHL_PASSWORD');
  assert.equal(readFileSync(f, 'utf8'), SENTINEL);
  assert.equal(statSync(f).mode & 0o777, 0o600);
  assert.equal(statSync(join(dir, 'state', 'secrets', 'seat-a')).mode & 0o777, 0o700);
  const con = new Database(db, { readonly: true });
  const row = con.prepare('SELECT * FROM approval_requests WHERE id = ?').get(rid) as any;
  assert.equal(row.status, 'answered');
  assert.match(row.answer_text, /^stored as GHL_PASSWORD \(fp [0-9a-f]{12}\)/);
  for (const t of con.prepare("SELECT name FROM sqlite_master WHERE type='table'").all() as any[]) {
    for (const r of con.prepare(`SELECT * FROM "${t.name}"`).all() as any[]) {
      assert.ok(!JSON.stringify(r).includes(SENTINEL), `db table ${t.name} carries the value`);
    }
  }
  con.close();
  assert.ok(!readFileSync(join(dir, 'state', 'secrets', 'audit.jsonl'), 'utf8').includes(SENTINEL));
  assert.ok(!log.includes(SENTINEL), 'log carries the value');
  assert.deepEqual(readdirSync(join(dir, 'state', 'secrets', 'seat-a')), ['GHL_PASSWORD']);
});

test('server.ts mounts the secure form route BEFORE the global JSON parser', () => {
  const src = readFileSync(join(process.cwd(), 'src', 'server.ts'), 'utf8');
  const route = src.indexOf("app.use('/api/secrets', createSecretsRouter())");
  const json = src.indexOf('app.use(express.json(');
  assert.ok(route > 0 && json > 0 && route < json, 'the route must come first, or a malformed body reaches the default handler');
});

test('the store outlasts its 30 s db wait, and the dashboard proxy in front outlasts the store, for this route only', () => {
  assert.ok(SECRET_STORE_TIMEOUT_MS > 60000, 'the store can wait 30 s for the card read and 30 s more for the answer');
  const proxy = readFileSync(new URL('../../../dashboard-proxy.js', import.meta.url), 'utf8');
  const m = proxy.match(/SECRET_SUBMIT_PROXY_TIMEOUT_MS=(\d+)/);
  assert.ok(m, 'dashboard-proxy.js has its own secure-form submit timeout');
  assert.ok(Number(m![1]) > SECRET_STORE_TIMEOUT_MS,
    `proxy ${m![1]} ms must outlast the store's ${SECRET_STORE_TIMEOUT_MS} ms, or the browser gets a 502 for a value still landing`);
  assert.match(proxy, /isSecretSubmit\(req\)\?SECRET_SUBMIT_PROXY_TIMEOUT_MS:/);
  const fn = proxy.match(/function isSecretSubmit\(req\)\{return (.*?);\}/);
  assert.ok(fn);
  const isSecretSubmit = new Function('req', `return ${fn![1]};`) as (r: { method: string; url: string }) => boolean;
  assert.equal(isSecretSubmit({ method: 'POST', url: '/api/secrets/apr_1/submit' }), true);
  assert.equal(isSecretSubmit({ method: 'POST', url: '/api/secrets/apr_1/submit?x=1' }), true);
  assert.equal(isSecretSubmit({ method: 'GET', url: '/api/secrets/apr_1/submit' }), false);
  assert.equal(isSecretSubmit({ method: 'POST', url: '/api/secrets/apr_1/submit-x' }), false);
  assert.equal(isSecretSubmit({ method: 'POST', url: '/api/secrets/a/b/submit' }), false);
});

test('the API answers on the store\'s verdict line, not when the process exits (the resume runs after it)', async () => {
  const dir = testTmpDir('secret-verdict');
  mkdirSync(dir, { recursive: true });
  const stub = join(dir, 'store_stub.py');
  writeFileSync(stub, 'import json, sys, time\nsys.stdin.read()\n' +
    'print(json.dumps({"ok": True, "status": 200, "id": "apr_x", "name": "N", "stored": ["N"], "bytes": [1]}), flush=True)\n' +
    'time.sleep(8)\n');
  const t0 = Date.now();
  const out = await runSecretStore('apr_x', 'operator', '{"fields":{"value":"v"}}', stub);
  assert.equal(out.status, 200);
  assert.ok(Date.now() - t0 < 4000, `answered after ${Date.now() - t0} ms: it waited for the process to exit`);
});
