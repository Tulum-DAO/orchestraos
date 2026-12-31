/**
 * The seat whose chat is open (card chip part 2). A card answered from inside an agent's chat tells the API which
 * chat it was (`chat_seat` on the answer body), and the server sends that seat the #988 notice
 * (scripts/card_chat_notice.py: "[CARD RESOLVED apr_x] ... from your chat"), so it does not ask again. Outside a
 * chat (the Approvals page) there is no seat and nothing is added.
 */
import { createContext, useContext } from 'react';

export const ChatSeatContext = createContext<string | undefined>(undefined);

export function useChatSeat(): string | undefined {
  return useContext(ChatSeatContext);
}

/** The answer body with `chat_seat` when a chat is open; unchanged otherwise. */
export function withChatSeat<T extends Record<string, unknown>>(body: T, seat: string | undefined): T & { chat_seat?: string } {
  return seat ? { ...body, chat_seat: seat } : body;
}
