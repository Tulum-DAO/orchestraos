/**
 * A card's person-job fields (contract now-tray v1.6, person briefs step 4), checked where the API serves them. The
 * same rules as scripts/card_job.py: approval.py's feed already checks them, but the chat's /decisions and a card
 * opened by reference read the ledger directly, so a hand-written row must fail here too. A value that fails is
 * served as null.
 *
 *   job_id     "job_" + 1..64 of [A-Za-z0-9_-] (intake-dev / postcall-dev: "job_" + sha1(...)[:12])
 *   prep_done  the "already done" summary: one line (whitespace runs collapsed), 1..300 characters
 */
const JOB_ID = /^job_[A-Za-z0-9_-]{1,64}$/;
const PREP_DONE_MAX = 300;
// eslint-disable-next-line no-control-regex
const CONTROL = /[\u0000-\u001f\u007f\u2028\u2029]/;

export function servedJobId(v: unknown): string | null {
  return typeof v === 'string' && JOB_ID.test(v) ? v : null;
}

export function servedPrepDone(v: unknown): string | null {
  if (typeof v !== 'string') return null;
  // Python's str.split() whitespace, then one space between words
  const t = v.split(/\s+/u).filter(Boolean).join(' ');
  // lengths in code points, as Python's len() counts them
  if (!t || [...t].length > PREP_DONE_MAX || CONTROL.test(t)) return null;
  return t;
}

function jsonObject(v: unknown): Record<string, unknown> | null {
  if (typeof v === 'string' && v) {
    try { v = JSON.parse(v); } catch { return null; }
  }
  return v && typeof v === 'object' && !Array.isArray(v) ? v as Record<string, unknown> : null;
}

/** A ledger row's {job_id, prep_done} from its evidence, each null when absent or malformed. */
export function rowJob(row: { evidence?: unknown }): { job_id: string | null; prep_done: string | null } {
  const ev = jsonObject(row.evidence) || {};
  return { job_id: servedJobId(ev.job_id), prep_done: servedPrepDone(ev.prep_done) };
}
