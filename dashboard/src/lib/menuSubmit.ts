/**
 * menuSubmit.ts — POST /api/agents/:id/menu-submit, shared by the multi-part card and a tick-box menu.
 * submitOutcome: null only when the answer reached the agent.
 */
import { checkboxSubmit, type MenuPart, type PartAnswer } from './multiPart.ts';

export interface GatewayReply {
  ok?: boolean; reason?: string; error?: string; detail?: string; walk_complete?: boolean; parts?: MenuPart[]; delivered?: boolean;
  /** A replay that did not deliver: why, and the step it stopped at. */
  delivery?: string; replay?: { reason?: string; phase?: string } | null;
}

export async function postJson(url: string, body: unknown): Promise<{ status: number; body: GatewayReply }> {
  try {
    const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    return { status: r.status, body: await r.json().catch(() => ({})) };
  } catch {
    return { status: 0, body: {} };
  }
}

export function submitProblem(status: number, body: GatewayReply): string {
  if (status === 0) return 'Couldn’t reach OrchestraOS. Nothing was sent.';
  const r = body?.reason;
  if (r === 'card_mismatch' || r === 'instance_mismatch') return 'This question was replaced by a newer one. Check the agent’s screen.';
  if (r === 'no_durable_row') return 'The question isn’t on the server yet. Try again in a moment.';
  if (r === 'free_text_not_armed') return 'Typing your own words is switched off on this server.';
  return `Couldn’t send: ${body?.error || body?.detail || r || `error ${status}`}.`;
}

const STOPPED: Record<string, string> = {
  toggle_not_landed: 'a tick did not land',
  review_mismatch: 'the review screen did not match the answers',
  unverified_submit: 'the screen did not show it submitted',
  send_failed: 'the keys could not be sent',
  no_session: 'the agent’s session was not found',
};

/** Null when the answer reached the agent, else what the card says. The card stays open to send again. */
export function submitOutcome(status: number, body: GatewayReply): string | null {
  if (status !== 200 || body.ok === false) return submitProblem(status, body);
  if (body.delivered === true) return null;
  if (body.delivered === false && body.delivery === 'menu_gone') return null;
  const reason = body.replay?.reason || body.delivery || null;
  const phase = body.replay?.phase || null;
  const why = reason ? `${STOPPED[reason] ?? reason}${phase ? ` (at ${phase})` : ''}` : 'the agent’s screen did not show it answered';
  return `Not confirmed: ${why}. Check the agent’s screen before sending again.`;
}

/** A tick-box menu's ticks, sent: null when answered, else what to say on the card. */
export async function answerCheckboxMenu(agentId: string, cardId: string | null, answers: PartAnswer[],
  post: typeof postJson = postJson): Promise<string | null> {
  if (!cardId) return 'You can answer in a moment, once this question reaches the server.';
  const body = checkboxSubmit(answers, cardId);
  if (!body) return 'Tick at least one choice, or type your own words.';
  const { status, body: reply } = await post(`/api/agents/${encodeURIComponent(agentId)}/menu-submit`, body);
  return submitOutcome(status, reply);
}
