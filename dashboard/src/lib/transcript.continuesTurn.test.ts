// A seat's mail typed in while the agent answers the operator stays in his turn (gm msg_9ef8c753, #1004): the server stamps
// it continues_turn, and the web's turn split must not start a turn there, or his answer after it loses byOperator and
// the catch-up (threadKit/catchUp.ts counts only byOperator replies) never shows it as his answer.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { buildRenderList, type ChatItem } from './transcript.ts';

const line = (uuid: string, role: 'user' | 'assistant', text: string, extra: Record<string, unknown> = {}) =>
  ({ kind: 'text', role, text, uuid, ts: '2026-12-31T06:30:00Z', ...extra }) as ChatItem;
const MAIL = '[MSG from peer-dev | high] (sent 0m ago) re: chip order — Read /tmp/agent-msg-x.md and act on it.';

const replyOf = (items: ChatItem[], text: string) =>
  buildRenderList(items).find((n) => n.kind === 'assistant' && (n as { text: string }).text === text) as
    { byOperator?: boolean } | undefined;

test("his answer after a seat's mail stamped continues_turn is still his (byOperator)", () => {
  const r = replyOf([line('p1', 'user', 'can I ask any agent about any card?'),
    line('q2', 'user', MAIL, { machine: 'relay', continues_turn: true }),
    line('p3', 'assistant', 'Yes, and I have added that.')], 'Yes, and I have added that.');
  assert.equal(r?.byOperator, true);
});

test('CONTROL: the same mail without the stamp opens its own turn, as before', () => {
  const r = replyOf([line('p1', 'user', 'can I ask any agent about any card?'),
    line('q2', 'user', MAIL, { machine: 'relay' }),
    line('p3', 'assistant', 'Yes, and I have added that.')], 'Yes, and I have added that.');
  assert.notEqual(r?.byOperator, true);
});
