/**
 * sendAccepted.ts — r65, the client half of orchestraos-builder PR #766 (contract msg_f6484c17, msg_ea275fde, msg_d590e37e).
 *
 * The composer declares client_caps 'send-accepted' (lib/agentSend). A send the server cannot finish typing within
 * 1.5 s is answered 202 {state:'accepted', client_send_id}: it is SAVED (nothing is lost if the page closes) and being
 * typed. The bubble then shows Queued at once, and is resolved from the server's own status for that id,
 * GET /api/agents/:id/send/:client_send_id -> {state, http_status, result}, where `result` is the exact body the POST
 * would have answered: it goes through the same rules as a POST answer (lib/agentSendFlow). Red only when that status
 * is a refusal or a failure; still accepted when the confirm window ends, or unconfirmed (the API restarted mid-typing):
 * the Queued, unconfirmed bubble its own transcript row retires, as for any unconfirmed send.
 */
import type { AgentSendResult } from './agentSend';

/** The ledger's states for a named send (#766 contract item 3). */
export type SendRowState = 'accepted' | 'delivered' | 'queued' | 'held' | 'unknown' | 'composer_hold' | 'refused' | 'failed'
  | 'unconfirmed';

export interface SendRow {
  client_send_id: string;
  state: SendRowState | string;
  http_status?: number;
  result?: Record<string, unknown> | null;
}

/** The hover words of a Queued bubble the server saved and is typing in. */
export const ACCEPTED_TIP = 'Saved by the server: being typed in. It stays here until the chat shows it.';

/** The status is read this often while it says accepted (the first read soon after the 202), each read given this long. */
export const STATUS_POLL_MS = [500, 1000, 1500, 2000, 3000] as const;
export const STATUS_READ_MS = 10_000;

/** The server saved the send and is typing it (202 accepted, a replay of one in flight included). */
export function isAccepted(r: AgentSendResult): boolean {
  return r.httpStatus === 202 && r.state === 'accepted';
}

const POST_STATES = new Set(['delivered', 'queued', 'held', 'unknown']);

/** A status row as the POST's answer would have been; null while the send is still being typed (accepted). */
export function rowAnswer(row: SendRow | null | undefined): AgentSendResult | null {
  if (!row || !row.state || row.state === 'accepted') return null;
  const stored = row.result && typeof row.result === 'object' ? row.result : null;
  if (stored && typeof row.http_status === 'number') {
    return { httpStatus: row.http_status, ...(POST_STATES.has(row.state) ? { state: row.state } : {}), ...stored } as AgentSendResult;
  }
  // No stored answer: said from the state alone. Typed but not confirmed is unknown (the transcript decides), never failed.
  if (row.state === 'unconfirmed') return { httpStatus: 502, state: 'unknown', reason: 'unconfirmed' };
  if (row.state === 'unknown') return { httpStatus: 502, state: 'unknown', reason: 'unverified_submit' };
  if (row.state === 'failed') return { httpStatus: row.http_status ?? 500 };
  if (row.state === 'refused') return { httpStatus: row.http_status ?? 400 };
  if (row.state === 'composer_hold') return { httpStatus: 409 };
  if (POST_STATES.has(row.state)) return { httpStatus: row.http_status ?? 200, state: row.state } as AgentSendResult;
  return null;
}

/** What the composer is told when the window ends with the send still being typed: unknown, the transcript decides. */
export const STILL_TYPING: AgentSendResult = { httpStatus: 0, state: 'unknown', reason: 'client_timeout' };

const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

/** Read the send's status by its id until it is more than accepted, or until `deadlineAt`. A read that fails or 404s
 *  (the row not visible yet) is read again; nothing but the server's status ends the wait early. */
export async function awaitSendStatus(agentId: string, clientSendId: string, deadlineAt: number,
  now: () => number = Date.now): Promise<AgentSendResult> {
  const url = `/api/agents/${encodeURIComponent(agentId)}/send/${encodeURIComponent(clientSendId)}`;
  for (let n = 0; ; n++) {
    const left = deadlineAt - now();
    if (left <= 0) return { ...STILL_TYPING };
    await sleep(Math.min(STATUS_POLL_MS[Math.min(n, STATUS_POLL_MS.length - 1)], left));
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), Math.max(1, Math.min(STATUS_READ_MS, deadlineAt - now())));
    try {
      const r = await fetch(url, { cache: 'no-store', signal: ctl.signal });
      if (r.ok) {
        const answer = rowAnswer(await r.json() as SendRow);
        if (answer) return { ...answer, client_send_id: clientSendId } as AgentSendResult;
      }
    } catch { /* read again */ } finally { clearTimeout(t); }
  }
}
