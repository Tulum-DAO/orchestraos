/**
 * POST /api/agents/:id/inject — what the route answers when the gateway did not type the words.
 *
 * The dashboard's verified inject (ChatInput, AgentCard) sends accepts:['held'] (gm msg_d97818fd, Q3): a busy seat
 * then gets the words HELD durably by the gateway (a gateway_hold row, delivered raw at the seat's next safe moment)
 * instead of a 409 or a 502. A held answer is a 200 that says so; the client shows "held, will deliver" and does not
 * resend. A caller that did not ask for held keeps the old 409 (busy) / 502 (anything else) contract.
 */
export interface GatewayInjectReply {
  delivered: boolean;
  held?: boolean;
  message_id?: string;
  busy?: boolean;
  reason?: string;
  state?: string;
  activity?: string;
  /** The gateway could not store the words to hold them (its 503): nothing was sent, nothing is kept. */
  hold_failed?: boolean;
}

/** Whether the request body asked for held answers: exactly accepts:[..., 'held', ...]. */
export function wantsHeld(body: unknown): boolean {
  const accepts = (body as { accepts?: unknown } | null | undefined)?.accepts;
  return Array.isArray(accepts) && accepts.includes('held');
}

/** The route's answer for a gateway reply that was NOT a delivery. */
export function injectRefusalReply(r: GatewayInjectReply): { status: number; body: Record<string, unknown> } {
  if (r.hold_failed) {
    return { status: 503, body: { injected: false, held: false, hold_failed: true, reason: r.reason, state: r.state } };
  }
  if (r.held) {
    return {
      status: 200,
      body: { injected: false, held: true, message_id: r.message_id, state: 'held_for_boundary',
              reason: r.reason, activity: r.activity },
    };
  }
  return {
    status: r.busy ? 409 : 502,
    body: { injected: false, busy: !!r.busy, reason: r.reason, state: r.state, activity: r.activity },
  };
}
