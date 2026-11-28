/**
 * A resent POST /api/agents/:id/send is one message, not two.
 *
 * The browser can lose a send's answer after the API delivered it ("TypeError: Failed to fetch"). The composer then
 * puts the words back, the person presses send again, and the agent got the message twice. The composer gives every
 * draft a client_send_id and reuses it on a retry of the same words, so a repeat inside TTL_MS is answered with the
 * first send's answer and nothing goes to the agent again.
 *
 * Keyed by (principal, agent, client_send_id): two people never share an entry. Only an answer whose words may have
 * reached the agent is kept (any 2xx, and an "unknown": keys typed, submit unconfirmed). A refusal where nothing was
 * sent (409/423 draft, 404, 400, a failed durable write) must be retryable at once, so it is forgotten as soon as it
 * is answered. A
 * repeat that arrives while the first is still running waits for it. In memory: an API restart forgets the map
 * (restarts happen at quiet minutes, so a resend that straddles one is rare).
 */
import { createHash } from 'crypto';

export const SEND_ID_RE = /^[A-Za-z0-9_-]{8,64}$/;
export const TTL_MS = 10 * 60_000;
export const MAX_ENTRIES = 2000;

export interface StoredAnswer { status: number; body: unknown }

/** first: run the send, then finish(). replay: answer with `answer`, send nothing. conflict: same id, other words. */
export type Claim =
  | { kind: 'first'; finish(answer: StoredAnswer | undefined, keep?: boolean): void }
  | { kind: 'replay'; answer: StoredAnswer; waited: boolean }
  | { kind: 'conflict' };

interface Entry {
  hash: string;
  at: number;
  answer?: StoredAnswer;
  done?: Promise<StoredAnswer | undefined>;
}

export interface SendDedupe {
  claim(principal: string, agent: string, id: string, hash: string): Promise<Claim>;
  size(): number;
}

/** What the words are, for "same id, other words": the text and the attachment ids, in order. */
export function sendHash(text: string, uploadIds: string[]): string {
  return createHash('sha256').update(JSON.stringify([text, uploadIds])).digest('hex');
}

/** The client's id when it has the right shape; anything else is ignored (the send runs as before). */
export function sendIdOf(raw: unknown): string | null {
  return typeof raw === 'string' && SEND_ID_RE.test(raw) ? raw : null;
}

export function createSendDedupe(opts: { ttlMs?: number; max?: number; now?: () => number } = {}): SendDedupe {
  const ttl = opts.ttlMs ?? TTL_MS;
  const max = opts.max ?? MAX_ENTRIES;
  const now = opts.now ?? Date.now;
  const map = new Map<string, Entry>();

  const sweep = () => {
    const t = now();
    for (const [k, e] of map) {
      if (t - e.at <= ttl) break;          // insertion order: the rest are newer
      if (e.done && !e.answer) continue;   // still running: never drop a claim under a live send
      map.delete(k);
    }
    // Over the cap, the oldest ANSWERED entries go. A claim whose send is still running is never dropped: a repeat
    // would then find no entry and send a second time. Running claims are bounded by the sends in flight.
    if (map.size > max) {
      for (const [k, e] of map) {
        if (map.size <= max) break;
        if (e.answer) map.delete(k);
      }
    }
  };

  async function claim(principal: string, agent: string, id: string, hash: string): Promise<Claim> {
    sweep();
    const key = JSON.stringify([principal, agent, id]);
    for (;;) {
      const e = map.get(key);
      if (!e) break;
      if (e.hash !== hash) return { kind: 'conflict' };
      if (e.answer) return { kind: 'replay', answer: e.answer, waited: false };
      const answer = await e.done;
      if (answer) return { kind: 'replay', answer, waited: true };
      // the first send was refused or failed and was forgotten: this one runs (loop: someone may have claimed it)
    }
    let settle!: (a: StoredAnswer | undefined) => void;
    const entry: Entry = { hash, at: now(), done: new Promise((r) => { settle = r; }) };
    map.set(key, entry);
    sweep();                                 // the cap holds after this claim too
    return {
      kind: 'first',
      finish(answer, keep = !!answer && answer.status >= 200 && answer.status < 300) {
        if (answer && keep) {
          entry.answer = answer;
          entry.at = now();
          map.delete(key);
          map.set(key, entry);              // re-insert: TTL runs from the answer, and order stays by age
        } else if (map.get(key) === entry) {
          map.delete(key);
        }
        settle(entry.answer);
      },
    };
  }

  return { claim, size: () => map.size };
}

/** One line per replay or conflict, so the lost-answer case can be counted: agent, principal, key prefix, result. */
export function logDedupe(agent: string, principal: string, id: string, result: string): void {
  console.log(`[send-dedupe] agent=${agent} principal=${principal} key=${id.slice(0, 8)} result=${result}`);
}
