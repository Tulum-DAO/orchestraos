/**
 * agentSendFlow.ts — one send from a chat composer to an agent, start to finish.
 *
 * Shared by the full agent page (Composer) and the floating agent pane (AgentCard) so both behave
 * the same: upload any files, POST /api/agents/:id/send (the held-aware route), and turn the
 * answer into what ChatInput does next. When the outcome is UNKNOWN (typed but unconfirmed, no
 * answer in time, or the connection dropped mid-request) it checks the agent's transcript before
 * saying anything, by sendOutcome.ts's rules: found -> treat as delivered; not found -> "couldn't
 * confirm". "Not sent" is said only when the server definitively refused.
 */
import { withTimeout, SendTimeout } from './composerSend';
import { waitForChatCli } from './devSwitchHold';
import {
  sendToAgent, isDelivered, isQueued, isHeld, isComposerHold, isUnknown, describeSendState, COULDNT_CONFIRM,
  type SendAttachment, type AgentSendResult,
} from './agentSend';
import { STATE_COPY } from './stateCopy';
import { classify, requiresProbe, rowEvidences } from './sendOutcome';
import { kindFor, userRows, type PendingAnswer, type PendingKind } from './pendingSends';
import { fetchTranscript } from './transcript';
import { isAccepted, awaitSendStatus, ACCEPTED_TIP, STILL_TYPING } from './sendAccepted';

export interface ComposerSendResult {
  ok: boolean;
  note?: string;
  queued?: boolean;
  held?: boolean;
  refused?: boolean;
  /** The same id was used for different words: the next send must take a new one. */
  forgetSendId?: boolean;
  composer_text?: string;
  stranded?: { text?: string; age_s?: number };
  /** Present when the server accepted it: the bubble to show in place of the box's text. */
  pending?: { text: string; kind: PendingKind; pointer?: string; tooltip?: string; unconfirmed?: boolean };
}

/** How long a named send may stay "accepted" before the bubble says it is not confirmed yet. */
export const CONFIRM_TIMEOUT_MS = 60_000;

/** A saved send whose status never became a delivery or a refusal. */
export const UNCONFIRMED_TIP = 'Not confirmed yet: it stays here until the chat shows it.';

/** How long each transcript probe read may take. The send still settles inside the bubble's hold. */
export const PROBE_READ_MS = 15_000;

/** Each file's upload, by the File itself: a resend of the same file carries the same upload id. */
const uploads = new WeakMap<File, Promise<SendAttachment>>();

function forgetUpload(file: File): void {
  uploads.delete(file);
}

function uploadAttachment(file: File): Promise<SendAttachment> {
  let up = uploads.get(file);
  if (!up) {
    up = uploadOnce(file);
    uploads.set(file, up);
    up.catch(() => {});
  }
  return up;
}

async function uploadOnce(file: File): Promise<SendAttachment> {
  const formData = new FormData();
  formData.append('file', file);
  const res = await fetch('/api/uploads', { method: 'POST', body: formData });
  if (!res.ok) throw new Error(`Upload failed: ${res.status}`);
  const data = await res.json();
  if (!data?.filename) throw new Error('Upload failed: no file name');
  const name = typeof data.originalname === 'string' && data.originalname.trim() ? data.originalname : file.name;
  return { upload_id: data.filename, ...(name ? { name } : {}) };
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/** How many items the "did it land" probe reads: a one-off read, not a render, so wider than the chat's window (on a
 *  busy seat more than 40 items can follow the send's row within the probe's 1.5 s). */
export const PROBE_WINDOW = 150;

/**
 * Does the agent's transcript show this send? true / false / null (could not check). Only rows
 * that were not on screen at send time count, so an older identical message is not evidence.
 * Looks twice: the agent logs the line a moment after the submit.
 */
export async function transcriptShows(
  agentId: string, sent: string, pointer: string | undefined, priorRowIds: ReadonlySet<string> | undefined,
): Promise<boolean | null> {
  for (let attempt = 0; attempt < 2; attempt++) {
    if (attempt) await sleep(1500);
    try {
      const ctl = new AbortController();
      const r = await withTimeout(fetchTranscript(agentId, PROBE_WINDOW, { signal: ctl.signal }), PROBE_READ_MS)
        .finally(() => ctl.abort());
      const rows = userRows(r.items || []).filter((row) => !priorRowIds?.has(row.id));
      if (rows.some((row) => rowEvidences(sent, row.text, pointer))) return true;
    } catch {
      return null;
    }
  }
  return false;
}

export async function sendFromComposer(
  agentId: string,
  { text, attachments }: { text: string; attachments: File[] },
  { force, priorRowIds, clientSendId, onAccepted }: {
    force: boolean;
    priorRowIds?: ReadonlySet<string>;
    /** Sent as client_send_id so a resend of the same words is one message, and a slow type can answer 202. */
    clientSendId?: string;
    /** The server saved it and is typing it: the Queued bubble to show while its status is read. */
    onAccepted?: (pending: PendingAnswer) => void;
  },
): Promise<ComposerSendResult> {
  let uploaded: SendAttachment[] | undefined;
  try {
    uploaded = attachments.length ? await withTimeout(Promise.all(attachments.map(uploadAttachment))) : undefined;
  } catch {
    // Nothing was sent yet: the upload is before the send. A failed upload is tried again next time.
    for (const f of attachments) forgetUpload(f);
    return { ok: false, note: "Couldn't upload the file — nothing was sent. Your message and file are still here." };
  }

  // Just back from Dev: wait (at most 3 s) for the switch's answer, so the message reaches the booted CLI.
  await waitForChatCli(agentId);

  const startedAt = Date.now();
  let result: AgentSendResult;
  try {
    result = await withTimeout(sendToAgent(agentId, { text, attachments: uploaded }, { force, ...(clientSendId ? { clientSendId } : {}) }),
      CONFIRM_TIMEOUT_MS);
  } catch (err) {
    // No answer in time: the request may still land. Look before saying anything.
    if (!(err instanceof SendTimeout)) throw err;
    result = { httpStatus: 0, state: 'unknown', reason: 'client_timeout' };
  }

  // Saved and being typed: Queued now, then the server's own status for this id is the answer.
  let fromAccepted = false;
  if (isAccepted(result)) {
    fromAccepted = true;
    onAccepted?.({ text: result.sent_text || text, kind: 'sent', tooltip: ACCEPTED_TIP, accepted: true });
    const id = result.client_send_id || clientSendId;
    result = id ? await awaitSendStatus(agentId, id, startedAt + CONFIRM_TIMEOUT_MS) : { ...STILL_TYPING };
  }

  const sent = result.sent_text || text;
  const pointer = result.chip_dodge_pointer;

  if (isDelivered(result)) {
    const kind = kindFor('delivered', result.agent_state);
    return { ok: true, note: kind === 'queuedInTurn' ? STATE_COPY.queuedOk : undefined, pending: { text: sent, kind, pointer } };
  }
  if (isHeld(result) || isQueued(result)) {
    const kind = kindFor(isHeld(result) ? 'held' : 'queued');
    return {
      ok: false, queued: isQueued(result), held: isHeld(result), note: describeSendState(result) || undefined,
      pending: { text: sent, kind, pointer },
    };
  }
  if (isComposerHold(result)) {
    // A REFUSAL: the agent's own box already holds text. Nothing was sent; offer the overwrite.
    return { ok: false, refused: true, note: describeSendState(result), composer_text: result.composer_text, stranded: result.stranded };
  }

  // Unknown, or the connection failed mid-request: check the transcript first.
  const network = result.httpStatus === 0 && !isUnknown(result);
  if (isUnknown(result) || network) {
    const probe = requiresProbe(result.reason) ? await transcriptShows(agentId, sent, pointer, priorRowIds) : null;
    if (classify(result.reason, probe) === 'delivered') {
      return { ok: true, pending: { text: sent, kind: 'sent', pointer } };
    }
    // Only a send the server already saved (202) stays Queued when its status never becomes a delivery.
    // A lost POST answer, with no 202, keeps the words in the box.
    if (fromAccepted && isUnknown(result) && requiresProbe(result.reason)) {
      return { ok: true, pending: { text: sent, kind: 'sent', pointer, tooltip: UNCONFIRMED_TIP, unconfirmed: true } };
    }
    if (network && probe === null) {
      return { ok: false, note: "Can't reach the server — your message is still here. Check the conversation before sending again." };
    }
    return { ok: false, note: COULDNT_CONFIRM };
  }

  // A definite failure: nothing was delivered. The next send of these words takes a new id, so Send
  // again does not replay this answer. Unknown, a dropped connection, and a refusal keep theirs.
  return { ok: false, note: describeSendState(result) || 'Not sent.', forgetSendId: true };
}
