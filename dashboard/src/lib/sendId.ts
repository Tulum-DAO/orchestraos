/**
 * sendId.ts — the composer's client_send_id for POST /api/agents/:id/send (r56, resend dedupe; server contract in
 * orchestraos-builder msg_7a6d71e8). One id per pending bubble, kept with its words when they come back to the box
 * (putBack): a resend of the unchanged words reuses it, so a send that reached the agent though its answer was lost
 * ("Failed to fetch") is answered as a replay of its first answer, never typed twice. Any edit, another file, a force
 * retry or another agent gets a new one. The kept id lives only as long as its words sit in the box unchanged: edited,
 * cleared, it is forgotten (review r56 M2: a later message with the same words is a new message), and after the
 * server's own window (KEEP_MS) it is not used. Taken by the resend that uses it, so two bubbles never share one (review
 * m1), and only its own id is ever forgotten (another bubble's settling never drops it: review r2). In memory only.
 */

/** The server's shape: anything else it ignores. */
export const SEND_ID_RE = /^[A-Za-z0-9_-]{8,64}$/;

export function newSendId(): string {
  const c = (globalThis as { crypto?: Crypto }).crypto;
  // randomUUID needs a secure context; the tailnet page is https, a plain-http dev page falls back
  if (c && typeof c.randomUUID === 'function') return c.randomUUID();
  const b = new Uint8Array(16);
  if (c && typeof c.getRandomValues === 'function') c.getRandomValues(b);
  else for (let i = 0; i < b.length; i++) b[i] = Math.floor(Math.random() * 256);
  return Array.from(b, (x) => x.toString(16).padStart(2, '0')).join('');
}

/** Each file by the File itself, as its upload is (lib/agentSendFlow): a file picked again is a new upload, so a new
 *  message to the server (review r3 MINOR 5: name and size said "same" where the server's upload ids differ). */
const fileIds = new WeakMap<object, number>();
let fileSeq = 0;
function fileId(f: object): number {
  let n = fileIds.get(f);
  if (n === undefined) { n = ++fileSeq; fileIds.set(f, n); }
  return n;
}

/** What makes two sends the same message: its words as sent and the files with it. */
export function sendKey(text: string, files: readonly object[]): string {
  return [text, ...files.map((f) => `#${fileId(f)}`)].join('\u0000');
}

/** A send whose words went back to the box: its id, what it was keyed on, the box text it came back as, and the rows
 *  that were on screen when it first went (its resend must not count its own row as an older one: review m2). */
export interface KeptSend { id: string; key: string; box: string; priorRowIds?: ReadonlySet<string>; at?: number }

/** How long the server keeps an id's first answer (orchestraos-builder sendDedupe TTL_MS): after it, a resend is a new
 *  send there anyway, and the first send's rows must not stand in for the rows on screen now (review r2 MINOR 2). */
export const KEEP_MS = 10 * 60_000;

const kept = new Map<string, KeptSend>();

/** The id for this send: the kept one (taken) when these are the same words coming back, else a new one. */
export function takeSendId(agentId: string, key: string, force: boolean, now = Date.now()): { id: string; priorRowIds?: ReadonlySet<string>; at?: number } {
  const k = kept.get(agentId);
  if (k) kept.delete(agentId);
  if (!force && k && k.key === key && now - (k.at ?? now) < KEEP_MS) return { id: k.id, at: k.at, ...(k.priorRowIds ? { priorRowIds: k.priorRowIds } : {}) };
  return { id: newSendId() };
}

/** The words went back to the box (nothing was sent, or nothing is known): their id goes with them. */
export function keepSendId(agentId: string, send: KeptSend): void {
  kept.set(agentId, { ...send, at: send.at ?? Date.now() });
}

/** This id's words left the box, or the server said it is spent: forgotten, never another bubble's. */
export function forgetSendId(agentId: string, id: string): void {
  if (kept.get(agentId)?.id === id) kept.delete(agentId);
}

/** What is kept for this agent, if anything (the forced path: the refused attempt's id for the same words). */
export function keptSend(agentId: string): KeptSend | undefined {
  return kept.get(agentId);
}

/** The box changed: a kept id whose words are no longer there exactly as they came back is forgotten. */
export function forgetIfEdited(agentId: string, box: string): void {
  const k = kept.get(agentId);
  if (k && k.box !== box) kept.delete(agentId);
}
