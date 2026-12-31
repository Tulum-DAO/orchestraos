import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { withChatSeat } from './chatSeat.ts';

test('card chip: an answer from inside a chat names the chat seat; outside a chat the body is unchanged', () => {
  assert.deepEqual(withChatSeat({ option_n: '1' }, 'gm'), { option_n: '1', chat_seat: 'gm' });
  assert.deepEqual(withChatSeat({ option_n: '1' }, undefined), { option_n: '1' });
});

test('every chat answer site sends the seat, and the agent chat provides it', () => {
  const src = (p: string) => readFileSync(new URL(p, import.meta.url), 'utf-8');
  assert.match(src('../components/chat/DecisionQuestion.tsx'), /\/answer`, withChatSeat\(body, seat\)\)/);
  assert.match(src('../components/chat/OptionsMenuCard.tsx'), /\/answer`, withChatSeat\(body, seat\)\)/);
  assert.match(src('../components/chat/DecisionCard.tsx'), /post\(req\.path, withChatSeat\(req\.body, seat\)\)/);
  assert.match(src('../components/chat/TranscriptChatView.tsx'), /<ChatSeatContext\.Provider value=\{agentId\}>/);
});
