/**
 * "Clear it and send mine" (clear_draft) on POST /api/agents/:id/send: Shaw's stranded-draft defect (gm msg_02cb4aa0).
 * A stranded "/login" in an agent's box must never force his words to be glued onto it. clear_draft (only with
 * force:true) reaches the gateway, which empties the box first; the 409 composer hold says whether it can (can_clear);
 * a clear the gateway could not verify is the same 409, with what the box still holds and the payload to retry.
 *
 * Run: npx tsx --test src/routes/agent-send.clear-draft.test.ts   (from api/)
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { Request, Response } from 'express';
import { handleAgentSend, type AgentSendDeps, type GatewayInjectResult } from './agent-send.js';

function req(body: any): Request {
  return { params: { id: 'gm' }, body, headers: {}, query: {} } as unknown as Request;
}

function fakeRes() {
  const calls: { status?: number; json?: any } = {};
  const res = {
    status(code: number) { calls.status = code; return res; },
    json(body: any) { calls.json = body; return res; },
  } as unknown as Response;
  return { res, calls };
}

type Seen = { force?: boolean; interrupt?: boolean; clear?: { draft?: string } };

function deps(reply: GatewayInjectResult, seen: Seen[] = []): AgentSendDeps {
  return {
    agentExists: () => true,
    resolveSession: (id: string) => `session-${id}`,
    gatewayInject: async (_s: string, _t: string, force?: boolean, interrupt?: boolean, clear?: { draft?: string }) => {
      seen.push({ force, interrupt, clear }); return reply;
    },
    msgStoreSend: async () => { throw new Error('never stored'); },
  };
}

const DELIVERED: GatewayInjectResult = { httpStatus: 200, ok: true, delivered: true, attempts: 1, cleared_draft: '/login' };

test('clear_draft with force reaches the gateway with the draft the person saw; the answer says what was cleared', async () => {
  const seen: Seen[] = [];
  const { res, calls } = fakeRes();
  await handleAgentSend(deps(DELIVERED, seen), req({ text: 'ABCD', force: true, clear_draft: true, draft: '/login',
                                                     client_caps: ['send-states'] }), res);
  assert.equal(calls.status, 200);
  assert.equal(calls.json.state, 'delivered');
  assert.equal(calls.json.cleared, '/login');
  assert.deepEqual(seen, [{ force: true, interrupt: false, clear: { draft: '/login' } }]);
});

test('clear_draft without force, or not exactly true, never reaches the gateway as a clear', async () => {
  const seen: Seen[] = [];
  for (const body of [{ clear_draft: true }, { force: true, clear_draft: 'yes' }, { force: true, clear_draft: 1 }]) {
    const { res } = fakeRes();
    await handleAgentSend(deps({ httpStatus: 200, ok: true, delivered: true }, seen), req({ text: 'ABCD', ...body }), res);
  }
  assert.deepEqual(seen.map((s) => s.clear), [undefined, undefined, undefined]);
  assert.deepEqual(seen.map((s) => s.force), [false, true, true]);
});

test('a draft that is not a string is dropped; the clear still goes', async () => {
  const seen: Seen[] = [];
  const { res } = fakeRes();
  await handleAgentSend(deps(DELIVERED, seen), req({ text: 'ABCD', force: true, clear_draft: true, draft: { x: 1 } }), res);
  assert.deepEqual(seen[0].clear, {});
});

test('the composer hold carries can_clear from the gateway, and false when the gateway says nothing', async () => {
  for (const [gwCan, want] of [[true, true], [false, false], [undefined, false]] as const) {
    const { res, calls } = fakeRes();
    await handleAgentSend(deps({ httpStatus: 409, ok: false, reason: 'busy', state: 'stranded', composer_text: '/login',
                                 ...(gwCan === undefined ? {} : { can_clear: gwCan }) }),
                          req({ text: 'ABCD' }), res);
    assert.equal(calls.status, 409);
    assert.equal(calls.json.can_clear, want);
    assert.equal(calls.json.composer_text, '/login');
  }
});

test('clear_unverified is the same 409 with what the box still holds and the payload to retry', async () => {
  const { res, calls } = fakeRes();
  await handleAgentSend(deps({ httpStatus: 409, ok: false, reason: 'clear_unverified', state: 'stranded',
                               activity: "Couldn't clear the agent's input box, so nothing was typed.",
                               composer_text: '/login', can_clear: true }),
                        req({ text: 'ABCD', force: true, clear_draft: true }), res);
  assert.equal(calls.status, 409);
  assert.equal(calls.json.reason, 'clear_unverified');
  assert.equal(calls.json.composer_text, '/login');
  assert.equal(calls.json.busy, true);
  assert.equal(calls.json.payload.text, 'ABCD');
});

test('clear_unverified with an empty box text (another runtime) is still a 409, never stored', async () => {
  const { res, calls } = fakeRes();
  await handleAgentSend(deps({ httpStatus: 409, ok: false, reason: 'clear_unverified', state: 'idle',
                               activity: "This agent's input box can't be cleared from here, so nothing was typed.",
                               can_clear: false }),
                        req({ text: 'ABCD', force: true, clear_draft: true }), res);
  assert.equal(calls.status, 409);
  assert.equal(calls.json.reason, 'clear_unverified');
  assert.equal(calls.json.can_clear, false);
});
