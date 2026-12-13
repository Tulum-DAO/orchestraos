/**
 * B1 — POST /api/agents/:id/send (Agent Page v1, DEC-1789508247033721).
 * Drives handleAgentSend() directly with fake req/res + injected deps (the
 * gatewayInject/msgStoreSend boundary), same pattern as
 * unified-approvals.menu.test.ts — no supertest, no real HTTP server.
 *
 * Run: npx tsx --test src/routes/agent-send.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { Request, Response } from 'express';
import {
  handleAgentSend,
  buildMessageText,
  clientWantsSendStates,
  type AgentSendDeps,
  type GatewayInjectResult,
  type MsgStoreSendResult,
  MSG_STORE,
} from './agent-send.js';
import { resolveMsgStorePath } from './messages.js';
import { sanitizeDisplayName } from '../lib/displayName.js';

function req(opts: { params?: any; body?: any; headers?: Record<string, string>; query?: Record<string, string> } = {}): Request {
  return {
    params: opts.params || { id: 'gm' },
    body: opts.body || {},
    headers: opts.headers || {},
    query: opts.query || {},
  } as unknown as Request;
}

function fakeRes() {
  const calls: { status?: number; json?: any } = {};
  const res = {
    status(code: number) { calls.status = code; return res; },
    json(body: any) { calls.json = body; return res; },
  } as unknown as Response;
  return { res, calls };
}

function deps(overrides: Partial<AgentSendDeps> = {}): AgentSendDeps {
  return {
    agentExists: (id: string) => true,
    resolveSession: (id: string) => `session-${id}`,
    gatewayInject: async (): Promise<GatewayInjectResult> => ({ httpStatus: 200, ok: true, delivered: true, attempts: 1 }),
    msgStoreSend: async (): Promise<MsgStoreSendResult> => ({ sent: true, id: 'msg_test1' }),
    ...overrides,
  };
}

// ── delivered ────────────────────────────────────────────────────────────

test('delivered: capable client gets {state:"delivered"}', async () => {
  const { res, calls } = fakeRes();
  await handleAgentSend(deps(), req({
    body: { text: 'hi', client_caps: ['send-states'] },
  }), res);
  assert.equal(calls.status, 200);
  assert.equal(calls.json.state, 'delivered');
  assert.equal(calls.json.session, 'session-gm');
});

test('delivered: legacy client (no caps) gets {ok:true}, no state field', async () => {
  const { res, calls } = fakeRes();
  await handleAgentSend(deps(), req({ body: { text: 'hi' } }), res);
  assert.equal(calls.status, 200);
  assert.equal(calls.json.ok, true);
  assert.equal(calls.json.state, undefined);
});

// ── queued (durable-first fallback, non-prompt busy / unreachable) ───────

test('queued: gateway unreachable -> durable write -> {state:"queued"}', async () => {
  const { res, calls } = fakeRes();
  let sawWrite: any = null;
  const d = deps({
    gatewayInject: async () => ({ httpStatus: 0, ok: false, unreachable: true, error: 'ECONNREFUSED' }),
    msgStoreSend: async (params) => { sawWrite = params; return { sent: true, id: 'msg_q1' }; },
  });
  await handleAgentSend(d, req({ body: { text: 'do the thing', client_caps: ['send-states'] } }), res);
  assert.equal(calls.status, 200);
  assert.equal(calls.json.state, 'queued');
  assert.equal(calls.json.message_id, 'msg_q1');
  assert.ok(sawWrite);
  assert.equal(sawWrite.toAgent, 'session-gm');
  assert.match(sawWrite.body, /do the thing/);
});

test('queued: pane stopped (non-prompt busy) -> durable write -> queued', async () => {
  const { res, calls } = fakeRes();
  const d = deps({
    gatewayInject: async () => ({ httpStatus: 502, ok: false, reason: 'send_failed', state: 'stopped' }),
  });
  await handleAgentSend(d, req({ body: { text: 'x', client_caps: ['send-states'] } }), res);
  assert.equal(calls.json.state, 'queued');
});

// ── held (menu/permission prompt showing, and gateway-side mid-turn hold) ─

test('held: pane shows a menu/permission prompt (state=waiting) -> durable write -> held', async () => {
  const { res, calls } = fakeRes();
  const d = deps({
    gatewayInject: async () => ({ httpStatus: 409, ok: false, reason: 'busy', state: 'waiting', activity: 'Awaiting approval' }),
  });
  await handleAgentSend(d, req({ body: { text: 'x', client_caps: ['send-states'] } }), res);
  assert.equal(calls.status, 200);
  assert.equal(calls.json.state, 'held');
  assert.match(calls.json.reason, /menu\/permission prompt/);
});

test('held: gateway auto-converts a mid-turn working busy via accepts:held', async () => {
  const { res, calls } = fakeRes();
  const d = deps({
    gatewayInject: async () => ({ httpStatus: 200, ok: true, held: true, message_id: 'msg_held1' }),
  });
  await handleAgentSend(d, req({ body: { text: 'x', client_caps: ['send-states'] } }), res);
  assert.equal(calls.status, 200);
  assert.equal(calls.json.state, 'held');
  assert.equal(calls.json.message_id, 'msg_held1');
});

test('held: durable write itself fails -> never lie, 502 with state held', async () => {
  const { res, calls } = fakeRes();
  const d = deps({
    gatewayInject: async () => ({ httpStatus: 409, ok: false, reason: 'busy', state: 'waiting' }),
    msgStoreSend: async () => ({ sent: false, error: 'sqlite locked' }),
  });
  await handleAgentSend(d, req({ body: { text: 'x', client_caps: ['send-states'] } }), res);
  assert.equal(calls.status, 502);
  assert.equal(calls.json.state, 'held');
  assert.equal(calls.json.reason, 'durable_write_failed');
});

// The 502 error string used to be whatever msgStoreSend returned. On the real
// failure path that is an execFileSync message, which carries the entire argv:
// the msg_store.py path, --from/--to, and the mkdtemp body-file path. That is
// server-side detail and belongs in the log, not in a browser response.
// MUTATION: put `error: err` back as the raw write.error and this goes red.
test('502: the client body carries no command line, local path or tmp dir', async () => {
  const leaky =
    "Command failed: python3 /Users/someone/orchestraos/msg_store.py send --from gm --to build " +
    "--body-file /var/folders/xy/T/agent-send-Ab3d/body.txt\nsqlite3.OperationalError: database is locked";

  for (const caps of [['send-states'], []]) {
    const { res, calls } = fakeRes();
    const d = deps({
      gatewayInject: async () => ({ httpStatus: 409, ok: false, reason: 'busy', state: 'waiting' }),
      msgStoreSend: async () => ({ sent: false, error: leaky }),
    });
    await handleAgentSend(d, req({ body: { text: 'x', client_caps: caps } }), res);

    assert.equal(calls.status, 502, 'still a 502 — the status is not what leaked');
    const wire = JSON.stringify(calls.json);
    for (const secret of ['msg_store.py', '/Users/', '/var/folders/', 'body.txt', 'python3', '--body-file']) {
      assert.ok(!wire.includes(secret), `502 body leaked ${secret}: ${wire}`);
    }
    // ...and it must still SAY something, or the UI renders an empty red box.
    assert.ok(String(calls.json.error || '').length > 0, 'the client still needs a reason to show');
  }
});

// ── D4: composer-hold -> 409 with payload echoed, never queued underneath ─

test('409: composer has the operator\'s own unsubmitted text -> payload echoed, no durable write', async () => {
  const { res, calls } = fakeRes();
  let wrote = false;
  const d = deps({
    gatewayInject: async () => ({
      httpStatus: 409, ok: false, reason: 'busy', state: 'idle',
      activity: 'Composer has unsubmitted text', composer_text: 'operator was mid-sentence',
    }),
    msgStoreSend: async () => { wrote = true; return { sent: true, id: 'should-not-happen' }; },
  });
  await handleAgentSend(d, req({ body: { text: 'my new message', client_caps: ['send-states'] } }), res);
  assert.equal(calls.status, 409);
  assert.equal(calls.json.busy, true);
  assert.equal(calls.json.composer_text, 'operator was mid-sentence');
  assert.deepEqual(calls.json.payload, { text: 'my new message', attachments: undefined, client_caps: ['send-states'] });
  assert.equal(wrote, false, 'must never durable-write on top of a composer-hold');
});

test('409: stranded_input state -> payload echoed', async () => {
  const { res, calls } = fakeRes();
  const d = deps({
    gatewayInject: async () => ({
      httpStatus: 409, ok: false, reason: 'busy', state: 'stranded',
      stranded: { text: 'orphaned', age_s: 42 },
    }),
  });
  await handleAgentSend(d, req({ body: { text: 'x' } }), res);
  assert.equal(calls.status, 409);
  assert.deepEqual(calls.json.stranded, { text: 'orphaned', age_s: 42 });
  assert.ok(calls.json.payload);
});

// ── capability gate (D5) ──────────────────────────────────────────────────

test('clientWantsSendStates: body client_caps array', () => {
  assert.equal(clientWantsSendStates(req({ body: { client_caps: ['send-states'] } })), true);
});

test('clientWantsSendStates: X-Client-Capabilities header, comma-separated', () => {
  assert.equal(clientWantsSendStates(req({ headers: { 'x-client-capabilities': 'foo, send-states, bar' } })), true);
});

test('clientWantsSendStates: neither present -> false (legacy client)', () => {
  assert.equal(clientWantsSendStates(req({ body: { text: 'hi' } })), false);
});

// ── 400 validation ─────────────────────────────────────────────────────────

test('400: no text and no attachments', async () => {
  const { res, calls } = fakeRes();
  await handleAgentSend(deps(), req({ body: {} }), res);
  assert.equal(calls.status, 400);
});

// ── 404 unknown agent ────────────────────────────────────────────────────────

test('404: unknown agent id -> 404, no msg_store send, no tmux call', async () => {
  const { res, calls } = fakeRes();
  let resolveSessionCalled = false;
  let msgStoreSendCalled = false;
  const d = deps({
    agentExists: (id: string) => false,
    resolveSession: (id: string) => { resolveSessionCalled = true; return `session-${id}`; },
    msgStoreSend: async () => { msgStoreSendCalled = true; return { sent: true, id: 'should-not-send' }; },
  });
  await handleAgentSend(d, req({ params: { id: '__no_such_agent__' }, body: { text: 'probe' } }), res);
  assert.equal(calls.status, 404);
  assert.equal(calls.json.ok, false);
  assert.equal(calls.json.error, 'unknown agent');
  assert.equal(calls.json.agent, '__no_such_agent__');
  assert.equal(resolveSessionCalled, false, 'must not call resolveSession for unknown agent');
  assert.equal(msgStoreSendCalled, false, 'must not call msgStoreSend for unknown agent');
});

// ── marker grammar (extends ChatInput.tsx's existing [IMAGE:]/[FILE:] tags) ─

test('buildMessageText: no attachments -> plain trimmed text', () => {
  assert.equal(buildMessageText('  hello  ', undefined), 'hello');
});

test('buildMessageText: image attachment gets an [IMAGE: path] marker prefix', () => {
  const out = buildMessageText('caption', [{ upload_id: '1788683412_2w175n.png' }]);
  assert.match(out, /^\[IMAGE: .*1788683412_2w175n\.png\] caption$/);
});

test('buildMessageText: non-image attachment gets [FILE: path]', () => {
  const out = buildMessageText('', [{ upload_id: '1788683412_2w175n.pdf' }]);
  assert.match(out, /^\[FILE: .*1788683412_2w175n\.pdf\]$/);
});

test('buildMessageText: a named attachment keeps its original name in the shared [attached:] line (Shaw 12-13)', () => {
  // A zip sent as "call-transcripts-dec8-11.zip" reached the agent as a bare [FILE: …/1797194500_nokymx.zip]
  // and the chat showed the server name. The path stays server-generated; the name rides in the marker the
  // phone and Mac already write and read: [attached: "<name>" <abs-path> (<ext>, <size>)], one per line after the text.
  const out = buildMessageText('the transcripts', [{ upload_id: '1797194500_nokymx.zip', name: 'call-transcripts-dec8-11.zip' }],
    () => 105881);
  const [first, line] = out.split('\n');
  assert.equal(first, 'the transcripts');
  assert.match(line, /^\[attached: "call-transcripts-dec8-11\.zip" \/\S+\/state\/uploads\/1797194500_nokymx\.zip \(zip, 103 KB\)\]$/);
});

test('buildMessageText: the client name is display text only: sanitized, never a path, never breaks the line', () => {
  const out = buildMessageText('', [{ upload_id: '1797194500_abc123.png', name: 'a"b\n] ../../x.png' }], () => 2 * 1048576);
  assert.equal(out.split('\n').length, 1, 'one line, no injected newline');
  assert.match(out, /^\[attached: "a'b\] \.\.\/\.\.\/x\.png" \/\S+\/state\/uploads\/1797194500_abc123\.png \(png, 2\.0 MB\)\]$/);
});

test('buildMessageText: words that start with / never lead the message, so a file never turns them into a command', () => {
  const out = buildMessageText('/compact', [{ upload_id: '1797194500_abc123.pdf', name: 'r.pdf' }], () => 10);
  assert.ok(!out.startsWith('/'), out);
  assert.match(out, /^\[attached: "r\.pdf" \S+ \(pdf, 10 B\)\]\n\/compact$/);
});

test('sanitizeDisplayName: C1 controls (NEL breaks a line on the phone) and bidi overrides are removed', () => {
  assert.equal(sanitizeDisplayName('a\u0085b\u009fc.pdf'), 'abc.pdf');
  assert.equal(sanitizeDisplayName('inv\u202Efdp.exe\u2066x\u2069.pdf'), 'invfdp.exex.pdf');
});

test('buildMessageText: no name, or a file it cannot size, keeps the legacy leading marker', () => {
  assert.match(buildMessageText('hi', [{ upload_id: '1797194500_abc123.pdf' }], () => 10), /^\[FILE: \S+1797194500_abc123\.pdf\] hi$/);
  assert.match(buildMessageText('hi', [{ upload_id: '1797194500_abc123.pdf', name: 'r.pdf' }], () => null),
    /^\[FILE: \S+1797194500_abc123\.pdf\] hi$/);
  assert.match(buildMessageText('hi', [{ upload_id: '1797194500_abc123.pdf', name: '  ' }], () => 10),
    /^\[FILE: \S+1797194500_abc123\.pdf\] hi$/);
});

test('MSG_STORE resolves to the CODE checkout, never the data dir', () => {
  // test found (2026-09-30) that this was join(ORCHESTRA_DIR, 'msg_store.py') — the DATA dir,
  // a path that has never existed. So the durable-first fallback shelled out to a missing file
  // and answered {state:'held', reason:'durable_write_failed'} at HTTP 502: the safety net for
  // a pane that is down or busy could not write anywhere, the message was genuinely gone, and
  // the response read as safely-queued. Reproducible 100% of the time.
  //
  // The regression this guards is not "the path is wrong" but "someone recomputes the path
  // here instead of reusing the helper that already got it right". ORCHESTRA_DIR is the data
  // dir (state/, queue/, logs/); msg_store.py is CODE and lives in the checkout.
  const root = resolveMsgStorePath({ ORCHESTRA_ROOT: '/opt/orchestraos' }, import.meta.url);
  assert.equal(root, '/opt/orchestraos/msg_store.py');

  // With no ORCHESTRA_ROOT it walks up from the module (<root>/api/dist/routes/x.js), so it
  // still lands in the checkout rather than anywhere under the data dir.
  const derived = resolveMsgStorePath({}, import.meta.url);
  assert.ok(derived.endsWith('/msg_store.py'), derived);
  assert.ok(!derived.includes('/api/'), `must not resolve inside api/: ${derived}`);

  // The specific wrong answer must never come back: a data dir is not a code checkout.
  const wrong = resolveMsgStorePath({ ORCHESTRA_DIR: '/home/u/.orchestra' } as Record<string, string>, import.meta.url);
  assert.ok(!wrong.startsWith('/home/u/.orchestra'),
    'ORCHESTRA_DIR must not be consulted for a code path');

  // AND — the part that actually guards the bug. The assertions above only prove the HELPER
  // works; they pass just as happily while this module ignores it. I wrote them first, then
  // mutated MSG_STORE back to join(ORCHESTRA_DIR, 'msg_store.py') and NOTHING went red: a
  // vacuous guard for the very defect it was written for. This asserts the value the module
  // actually uses.
  assert.equal(MSG_STORE, resolveMsgStorePath(process.env, import.meta.url),
    'agent-send must USE the shared resolver, not recompute the path');
  assert.ok(!MSG_STORE.includes('/.orchestra/'),
    `MSG_STORE must not point into the data dir: ${MSG_STORE}`);
  assert.ok(MSG_STORE.endsWith('/msg_store.py'), MSG_STORE);
});

// ── force (review of #198): the 409 composer-hold promises a force retry; it must reach the gateway
test('force: an explicit force:true reaches the gateway; absent or truthy-but-not-true does not', async () => {
  const seen: (boolean | undefined)[] = [];
  const d = deps({ gatewayInject: async (_s: string, _t: string, force?: boolean) => {
    seen.push(force); return { httpStatus: 200, ok: true, delivered: true, attempts: 1 };
  } });
  for (const body of [{ text: 'hi', force: true }, { text: 'hi' }, { text: 'hi', force: 'yes' }]) {
    const { res } = fakeRes();
    await handleAgentSend(d, req({ body: { ...body, client_caps: ['send-states'] } }), res);
  }
  assert.deepEqual(seen, [true, false, false]);
});

// ── unknown: typed but unconfirmed (never stored, never "not sent") ───────

test('unknown: 502 unverified_submit -> {state:"unknown"}, NOT written to the store', async () => {
  const { res, calls } = fakeRes();
  let wrote = false;
  const d = deps({
    gatewayInject: async () => ({ httpStatus: 502, ok: false, delivered: false, reason: 'unverified_submit', state: 'idle' }),
    msgStoreSend: async () => { wrote = true; return { sent: true, id: 'msg_dup' }; },
  });
  await handleAgentSend(d, req({ body: { text: 'hello there', client_caps: ['send-states'] } }), res);
  assert.equal(calls.status, 502);
  assert.equal(calls.json.state, 'unknown');
  assert.equal(calls.json.reason, 'unverified_submit');
  assert.equal(wrote, false, 'a store row would deliver the message a second time');
});

test('unknown: legacy client gets ok:false with delivery:"unknown", still no store write', async () => {
  const { res, calls } = fakeRes();
  let wrote = false;
  const d = deps({
    gatewayInject: async () => ({ httpStatus: 502, ok: false, reason: 'unverified_submit' }),
    msgStoreSend: async () => { wrote = true; return { sent: true, id: 'x' }; },
  });
  await handleAgentSend(d, req({ body: { text: 'hi' } }), res);
  assert.equal(calls.json.ok, false);
  assert.equal(calls.json.delivery, 'unknown');
  assert.equal(wrote, false);
});

test('unknown: a gateway timeout is unknown too (it may have typed it), no store write', async () => {
  const { res, calls } = fakeRes();
  let wrote = false;
  const d = deps({
    gatewayInject: async () => ({ httpStatus: 0, ok: false, timedOut: true, error: 'The operation was aborted due to timeout' }),
    msgStoreSend: async () => { wrote = true; return { sent: true, id: 'x' }; },
  });
  await handleAgentSend(d, req({ body: { text: 'hi', client_caps: ['send-states'] } }), res);
  assert.equal(calls.json.state, 'unknown');
  assert.equal(calls.json.reason, 'gateway_timeout');
  assert.equal(wrote, false);
});

test('a refused connection (not a timeout) still durable-writes as queued', async () => {
  const { res, calls } = fakeRes();
  let wrote = false;
  const d = deps({
    gatewayInject: async () => ({ httpStatus: 0, ok: false, unreachable: true, error: 'ECONNREFUSED' }),
    msgStoreSend: async () => { wrote = true; return { sent: true, id: 'msg_q' }; },
  });
  await handleAgentSend(d, req({ body: { text: 'hi', client_caps: ['send-states'] } }), res);
  assert.equal(calls.json.state, 'queued');
  assert.equal(wrote, true);
});

test('send_failed (tmux refused the keys, nothing typed) is not "unknown"', async () => {
  const { res, calls } = fakeRes();
  const d = deps({ gatewayInject: async () => ({ httpStatus: 502, ok: false, reason: 'send_failed', state: 'idle' }) });
  await handleAgentSend(d, req({ body: { text: 'hi', client_caps: ['send-states'] } }), res);
  assert.notEqual(calls.json.state, 'unknown');
});

// ── chip_dodge_pointer + agent_state pass through ─────────────────────────

test('delivered: chip_dodge_pointer and the agent state pass through', async () => {
  const { res, calls } = fakeRes();
  const d = deps({
    gatewayInject: async () => ({ httpStatus: 200, ok: true, delivered: true, state: 'working', chip_dodge_pointer: '/tmp/agent-inject-1-abc.md' }),
  });
  await handleAgentSend(d, req({ body: { text: 'long', client_caps: ['send-states'] } }), res);
  assert.equal(calls.json.state, 'delivered');
  assert.equal(calls.json.agent_state, 'working');
  assert.equal(calls.json.chip_dodge_pointer, '/tmp/agent-inject-1-abc.md');
});

test('unknown: chip_dodge_pointer passes through so the client can probe by it', async () => {
  const { res, calls } = fakeRes();
  const d = deps({
    gatewayInject: async () => ({ httpStatus: 502, ok: false, reason: 'unverified_submit', chip_dodge_pointer: '/tmp/agent-inject-2-def.md' }),
  });
  await handleAgentSend(d, req({ body: { text: 'long', client_caps: ['send-states'] } }), res);
  assert.equal(calls.json.chip_dodge_pointer, '/tmp/agent-inject-2-def.md');
});

test('delivered without a pointer: no chip_dodge_pointer key at all', async () => {
  const { res, calls } = fakeRes();
  await handleAgentSend(deps(), req({ body: { text: 'hi', client_caps: ['send-states'] } }), res);
  assert.equal('chip_dodge_pointer' in calls.json, false);
});

test('sent_text: the exact text the agent got, markers included, on every accepted state', async () => {
  const att = { text: 'look', attachments: [{ upload_id: '1791455816_dr29ix.png' }], client_caps: ['send-states'] };
  for (const gw of [
    { httpStatus: 200, ok: true, delivered: true },
    { httpStatus: 200, ok: true, held: true, message_id: 'm1' },
    { httpStatus: 0, ok: false, unreachable: true },
  ] as GatewayInjectResult[]) {
    const { res, calls } = fakeRes();
    await handleAgentSend(deps({ gatewayInject: async () => gw }), req({ body: att }), res);
    assert.match(calls.json.sent_text, /^\[IMAGE: .*1791455816_dr29ix\.png\] look$/);
  }
});

// ── a person's /compact the gateway refused ─────────────────────────────

test('compact_refused: 409 with the gateway\'s own words, and nothing is stored as mail', async () => {
  for (const caps of [['send-states'], undefined]) {
    const { res, calls } = fakeRes();
    let wrote = false;
    const d = deps({
      gatewayInject: async () => ({ httpStatus: 409, ok: false, reason: 'compact_refused', detail: "Compacting isn't turned on for this agent yet." }),
      msgStoreSend: async () => { wrote = true; return { sent: true, id: 'should-not-happen' }; },
    });
    await handleAgentSend(d, req({ body: { text: '/compact', ...(caps ? { client_caps: caps } : {}) } }), res);
    assert.equal(calls.status, 409);
    assert.deepEqual(calls.json, { ok: false, reason: 'compact_refused', detail: "Compacting isn't turned on for this agent yet." });
    assert.equal(wrote, false, 'never delivered as mail');
  }
  // no detail from the gateway: still refused, in plain words
  const { res, calls } = fakeRes();
  await handleAgentSend(deps({ gatewayInject: async () => ({ httpStatus: 409, ok: false, reason: 'compact_refused' }) }),
                        req({ body: { text: '/compact' } }), res);
  assert.equal(calls.status, 409);
  assert.equal(calls.json.detail, "This agent can't compact right now.");
});

test('other refusals keep their durable-first fallback', async () => {
  const { res, calls } = fakeRes();
  let wrote = false;
  const d = deps({
    gatewayInject: async () => ({ httpStatus: 502, ok: false, reason: 'send_failed', state: 'stopped', detail: 'sample detail' }),
    msgStoreSend: async () => { wrote = true; return { sent: true, id: 'msg_q9' }; },
  });
  await handleAgentSend(d, req({ body: { text: '/compact', client_caps: ['send-states'] } }), res);
  assert.equal(calls.status, 200);
  assert.equal(calls.json.state, 'queued');
  assert.equal(calls.json.message_id, 'msg_q9');
  assert.equal(wrote, true);
});


// ── reply_to on the turn (reply threads P1, the API half) ───────────────────

const REPLY = { uuid: 'abc-123', excerpt: 'The folded header could carry the count' };
const PREFIXED = '[Replying to gm 21:42 Local: "The folded header could carry the count"] yes, and the time too';

test('reply_to: kept at every 2xx with the words as sent and the message id when there is one', async () => {
  const kept: any[] = [];
  const keep = (r: any) => { kept.push(r); };
  // delivered: no message id
  await handleAgentSend(deps({ recordReplyTo: keep }), req({ body: { text: PREFIXED, reply_to: REPLY } }), fakeRes().res);
  // gateway-held: the gateway's message id
  await handleAgentSend(deps({ recordReplyTo: keep, gatewayInject: async () => ({ httpStatus: 200, ok: true, held: true, message_id: 'msg_h1' }) }),
    req({ body: { text: PREFIXED, reply_to: REPLY } }), fakeRes().res);
  // durable-first (gateway unreachable): the store's id
  await handleAgentSend(deps({ recordReplyTo: keep, gatewayInject: async () => ({ httpStatus: 0, ok: false, unreachable: true, error: 'down' }) }),
    req({ body: { text: PREFIXED, reply_to: REPLY } }), fakeRes().res);
  assert.equal(kept.length, 3);
  for (const r of kept) {
    assert.equal(r.agent, 'gm');
    assert.equal(r.sent_text, PREFIXED, 'the words as sent, prefix included');
    assert.deepEqual(r.reply_to, REPLY);
    assert.ok(!Number.isNaN(Date.parse(r.ts)));
  }
  assert.equal('message_id' in kept[0], false);
  assert.equal(kept[1].message_id, 'msg_h1');
  assert.equal(kept[2].message_id, 'msg_test1');
});

test('reply_to: not kept on a refusal (409 composer text, 502 unknown, 404, 400)', async () => {
  const kept: any[] = [];
  const keep = (r: any) => { kept.push(r); };
  await handleAgentSend(deps({ recordReplyTo: keep, gatewayInject: async () => ({ httpStatus: 409, ok: false, reason: 'busy', state: 'working', composer_text: 'draft' }) }),
    req({ body: { text: PREFIXED, reply_to: REPLY } }), fakeRes().res);
  await handleAgentSend(deps({ recordReplyTo: keep, gatewayInject: async () => ({ httpStatus: 502, ok: false, reason: 'unverified_submit' }) }),
    req({ body: { text: PREFIXED, reply_to: REPLY } }), fakeRes().res);
  await handleAgentSend(deps({ recordReplyTo: keep, agentExists: () => false }), req({ body: { text: PREFIXED, reply_to: REPLY } }), fakeRes().res);
  await handleAgentSend(deps({ recordReplyTo: keep }), req({ body: { text: '', reply_to: REPLY } }), fakeRes().res);
  assert.deepEqual(kept, []);
});

test('reply_to: never part of what the agent receives, and no second quote header is added', async () => {
  const sent: string[] = [];
  const d = deps({ recordReplyTo: () => {}, gatewayInject: async (_s, text) => { sent.push(text); return { httpStatus: 200, ok: true, delivered: true }; } });
  await handleAgentSend(d, req({ body: { text: PREFIXED, reply_to: REPLY } }), fakeRes().res);
  await handleAgentSend(d, req({ body: { text: 'plain words', reply_to: REPLY } }), fakeRes().res);
  assert.equal(sent[0], PREFIXED);
  assert.equal(sent[1], 'plain words', 'the server adds no header of its own');
  for (const s of sent) assert.equal(s.includes('abc-123'), false, 'the uuid never reaches the agent');
});

test('reply_to: a bad uuid is dropped and the excerpt kept; no excerpt drops the field; a bad shape is ignored', async () => {
  const kept: any[] = [];
  const keep = (r: any) => { kept.push(r); };
  const d = deps({ recordReplyTo: keep });
  await handleAgentSend(d, req({ body: { text: PREFIXED, reply_to: { uuid: 'has space!', excerpt: 'q' } } }), fakeRes().res);
  await handleAgentSend(d, req({ body: { text: PREFIXED, reply_to: { uuid: 'abc' } } }), fakeRes().res);
  await handleAgentSend(d, req({ body: { text: PREFIXED, reply_to: 'abc' } }), fakeRes().res);
  await handleAgentSend(d, req({ body: { text: PREFIXED } }), fakeRes().res);
  assert.equal(kept.length, 1);
  assert.deepEqual(kept[0].reply_to, { excerpt: 'q' });
});

test('reply_to: a store that throws never fails the send', async () => {
  const { res, calls } = fakeRes();
  await handleAgentSend(deps({ recordReplyTo: () => { throw new Error('disk full'); } }),
    req({ body: { text: PREFIXED, reply_to: REPLY, client_caps: ['send-states'] } }), res);
  assert.equal(calls.status, 200);
  assert.equal(calls.json.state, 'delivered');
});

test('reply_to: without the dep nothing is kept and the send is unchanged', async () => {
  const { res, calls } = fakeRes();
  await handleAgentSend(deps(), req({ body: { text: PREFIXED, reply_to: REPLY } }), res);
  assert.equal(calls.status, 200);
  assert.equal(calls.json.sent_text, PREFIXED);
});

test('reply_to and interrupt on one send: the reply is kept and the answer carries the outcome and the Escape facts', async () => {
  // The two halves meet on every answer shape (#652 + #656 resolved together): a held answer after an Escape keeps the
  // reply under the gateway's message id AND says held / escape_sent; a delivered answer keeps it AND says its outcome.
  const kept: any[] = [];
  const keep = (r: any) => { kept.push(r); };
  let r = fakeRes();
  await handleAgentSend(deps({ recordReplyTo: keep, gatewayInject: async () => ({ httpStatus: 200, ok: true, held: true, message_id: 'msg_h9', outcome: 'held', escape_sent: true, turn_stopped: false }) }),
    req({ body: { text: PREFIXED, reply_to: REPLY, client_caps: ['send-states'], interrupt: true } }), r.res);
  assert.equal(r.calls.json.state, 'held');
  assert.equal(r.calls.json.outcome, 'held');
  assert.equal(r.calls.json.escape_sent, true);
  assert.equal(kept.length, 1);
  assert.equal(kept[0].message_id, 'msg_h9');
  assert.deepEqual(kept[0].reply_to, REPLY);
  r = fakeRes();
  await handleAgentSend(deps({ recordReplyTo: keep, gatewayInject: async () => ({ httpStatus: 200, ok: true, delivered: true, outcome: 'interrupted', interrupted: true, state: 'working' }) }),
    req({ body: { text: PREFIXED, reply_to: REPLY, client_caps: ['send-states'], interrupt: true } }), r.res);
  assert.equal(r.calls.json.state, 'delivered');
  assert.equal(r.calls.json.outcome, 'interrupted');
  assert.equal(r.calls.json.interrupted, true);
  assert.equal(kept.length, 2);
  assert.equal('message_id' in kept[1], false);
  assert.deepEqual(kept[1].reply_to, REPLY);
});

// ── interrupt send + honest outcome ─────────────────────────────────────────

test('interrupt: body interrupt:true reaches the gateway; absent, false or a truthy non-boolean does not', async () => {
  const seen: any[] = [];
  const d = deps({ gatewayInject: async (_s, _t, force, interrupt) => { seen.push({ force, interrupt }); return { httpStatus: 200, ok: true, delivered: true }; } });
  await handleAgentSend(d, req({ body: { text: 'now', interrupt: true } }), fakeRes().res);
  await handleAgentSend(d, req({ body: { text: 'later' } }), fakeRes().res);
  await handleAgentSend(d, req({ body: { text: 'later', interrupt: 'true' } }), fakeRes().res);
  await handleAgentSend(d, req({ body: { text: 'later', interrupt: 1 } }), fakeRes().res);
  assert.deepEqual(seen.map(x => x.interrupt), [true, false, false, false]);
});

test('interrupt: the ?interrupt=1 query flag is the same ask', async () => {
  const seen: any[] = [];
  const d = deps({ gatewayInject: async (_s, _t, _f, interrupt) => { seen.push(interrupt); return { httpStatus: 200, ok: true, delivered: true }; } });
  await handleAgentSend(d, req({ body: { text: 'now' }, query: { interrupt: '1' } }), fakeRes().res);
  await handleAgentSend(d, req({ body: { text: 'now' }, query: { interrupt: 'yes' } }), fakeRes().res);
  await handleAgentSend(d, req({ body: { text: 'now' }, query: { interrupt: ' 1 ' } }), fakeRes().res);      // trimmed, as the gateway does
  await handleAgentSend(d, req({ body: { text: 'now' }, query: { interrupt: ['1', '1'] as any } }), fakeRes().res);  // repeated flag
  assert.deepEqual(seen, [true, false, true, true]);
});

test('outcome: only the four known words pass the gateway parser; anything else is dropped, not forwarded', async () => {
  const { asOutcome, SEND_OUTCOMES } = await import('./agent-send.js');
  assert.deepEqual([...SEND_OUTCOMES], ['delivered-now', 'delivered-steer', 'interrupted', 'held']);
  for (const w of SEND_OUTCOMES) assert.equal(asOutcome(w), w);
  const warned: string[] = [];
  const origWarn = console.warn;
  console.warn = (...args: any[]) => { warned.push(args.join(' ')); };
  try {
    for (const bad of ['Delivered-Now', 'typed', 3, {}]) assert.equal(asOutcome(bad), undefined, String(bad));
    assert.equal(warned.length, 4, 'every unknown word is warned about');
    for (const empty of ['', undefined, null]) assert.equal(asOutcome(empty), undefined);
    assert.equal(warned.length, 4, 'an absent outcome is not a warning');
  } finally { console.warn = origWarn; }
});

test('escape_sent + turn_stopped ride every answer shape the gateway can give after an Escape', async () => {
  // durable-first fallback (a refusal the gateway could not hold, e.g. a stranded chip after Escape)
  let r = fakeRes();
  await handleAgentSend(deps({ gatewayInject: async () => ({ httpStatus: 409, ok: false, reason: 'busy', state: 'working', escape_sent: true, turn_stopped: true }) }),
    req({ body: { text: 'hi', client_caps: ['send-states'], interrupt: true } }), r.res);
  assert.equal(r.calls.status, 200);
  assert.equal(r.calls.json.state, 'queued');
  assert.equal(r.calls.json.outcome, 'held');
  assert.equal(r.calls.json.escape_sent, true);
  assert.equal(r.calls.json.turn_stopped, true);
  // gateway-held: turn_stopped carried too
  r = fakeRes();
  await handleAgentSend(deps({ gatewayInject: async () => ({ httpStatus: 200, ok: true, held: true, message_id: 'msg_h4', outcome: 'held', escape_sent: true, turn_stopped: false }) }),
    req({ body: { text: 'hi', client_caps: ['send-states'], interrupt: true } }), r.res);
  assert.equal(r.calls.json.escape_sent, true);
  assert.equal(r.calls.json.turn_stopped, false);
  // the 502 "unknown" answer (Enter unconfirmed after an Escape) keeps the facts too, for both client shapes
  for (const caps of [['send-states'], undefined]) {
    r = fakeRes();
    await handleAgentSend(deps({ gatewayInject: async () => ({ httpStatus: 502, ok: false, reason: 'unverified_submit', escape_sent: true, turn_stopped: true }) }),
      req({ body: { text: 'hi', ...(caps ? { client_caps: caps } : {}), interrupt: true } }), r.res);
    assert.equal(r.calls.status, 502);
    assert.equal(r.calls.json.escape_sent, true);
    assert.equal(r.calls.json.turn_stopped, true);
  }
  // without an Escape neither key appears on the durable-first answer
  r = fakeRes();
  await handleAgentSend(deps({ gatewayInject: async () => ({ httpStatus: 409, ok: false, reason: 'busy', state: 'working' }) }),
    req({ body: { text: 'hi', client_caps: ['send-states'] } }), r.res);
  assert.equal('escape_sent' in r.calls.json, false);
  assert.equal('turn_stopped' in r.calls.json, false);
});

test('escape_sent: a held or 409 answer after an interrupt says the agent\'s step was stopped', async () => {
  let r = fakeRes();
  await handleAgentSend(deps({ gatewayInject: async () => ({ httpStatus: 200, ok: true, held: true, message_id: 'msg_h2', outcome: 'held', escape_sent: true }) }),
    req({ body: { text: 'hi', client_caps: ['send-states'], interrupt: true } }), r.res);
  assert.equal(r.calls.json.state, 'held');
  assert.equal(r.calls.json.escape_sent, true);
  r = fakeRes();
  await handleAgentSend(deps({ gatewayInject: async () => ({ httpStatus: 409, ok: false, reason: 'busy', state: 'working', composer_text: 'restored draft', escape_sent: true }) }),
    req({ body: { text: 'hi', interrupt: true } }), r.res);
  assert.equal(r.calls.status, 409);
  assert.equal(r.calls.json.escape_sent, true);
  assert.equal(r.calls.json.composer_text, 'restored draft');
  r = fakeRes();
  await handleAgentSend(deps({ gatewayInject: async () => ({ httpStatus: 200, ok: true, held: true, message_id: 'msg_h3', outcome: 'held' }) }),
    req({ body: { text: 'hi', client_caps: ['send-states'] } }), r.res);
  assert.equal('escape_sent' in r.calls.json, false);
});

test('outcome: a delivered answer carries the gateway\'s outcome and the interrupt facts', async () => {
  for (const [gw, want] of [
    [{ outcome: 'delivered-now', state: 'idle' }, { outcome: 'delivered-now' }],
    [{ outcome: 'delivered-steer', state: 'working' }, { outcome: 'delivered-steer' }],
    [{ outcome: 'interrupted', interrupted: true, state: 'working' }, { outcome: 'interrupted', interrupted: true }],
    [{ outcome: 'delivered-steer', interrupt_failed: 'the turn did not stop within 3 s after Escape', state: 'working' },
     { outcome: 'delivered-steer', interrupt_failed: 'the turn did not stop within 3 s after Escape' }],
  ] as const) {
    const { res, calls } = fakeRes();
    await handleAgentSend(deps({ gatewayInject: async () => ({ httpStatus: 200, ok: true, delivered: true, attempts: 1, ...gw }) }),
      req({ body: { text: 'hi', client_caps: ['send-states'] } }), res);
    assert.equal(calls.status, 200);
    assert.equal(calls.json.state, 'delivered');
    for (const [k, v] of Object.entries(want)) assert.equal(calls.json[k], v, k);
    if (!('interrupted' in want)) assert.equal('interrupted' in calls.json, false);
  }
});

test('outcome: a gateway-held answer and a durable-first fallback both say held', async () => {
  let r = fakeRes();
  await handleAgentSend(deps({ gatewayInject: async () => ({ httpStatus: 200, ok: true, held: true, message_id: 'msg_h1', outcome: 'held' }) }),
    req({ body: { text: 'hi', client_caps: ['send-states'] } }), r.res);
  assert.equal(r.calls.json.state, 'held');
  assert.equal(r.calls.json.outcome, 'held');
  r = fakeRes();
  await handleAgentSend(deps({ gatewayInject: async () => ({ httpStatus: 0, ok: false, unreachable: true, error: 'down' }) }),
    req({ body: { text: 'hi', client_caps: ['send-states'] } }), r.res);
  assert.equal(r.calls.json.state, 'queued');
  assert.equal(r.calls.json.outcome, 'held');
});

test('outcome: a legacy client (no caps) gets the outcome beside ok:true', async () => {
  const { res, calls } = fakeRes();
  await handleAgentSend(deps({ gatewayInject: async () => ({ httpStatus: 200, ok: true, delivered: true, outcome: 'delivered-now' }) }),
    req({ body: { text: 'hi' } }), res);
  assert.equal(calls.json.ok, true);
  assert.equal(calls.json.outcome, 'delivered-now');
  assert.equal('state' in calls.json, false);
});
