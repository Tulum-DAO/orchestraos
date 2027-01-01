/**
 * A card's person-job fields (contract now-tray v1.6, person briefs step 4), checked where the API serves them. The
 * same rules as scripts/card_job.py: approval.py's feed already checks them, but the chat's /decisions and a card
 * opened by reference read the ledger directly, so a hand-written row must fail here too. A value that fails is
 * served as null.
 *
 *   job_id     "job_" + 1..64 of [A-Za-z0-9_-] (intake-dev / postcall-dev: "job_" + sha1(...)[:12])
 *   prep_done  the "already done" summary: one line (whitespace runs collapsed), 1..300 characters, and no control,
 *              invisible format (e.g. a right-to-left override) or line/paragraph separator character: cardLink's
 *              CONTROL set, the ASCII whitespace \t \n \v \f \r aside (those collapse to one space).
 *
 * Whitespace: JS's \s and Python's str.split() differ (Python splits on \x1c-\x1f and \x85, JS on \ufeff). Every one
 * of those is Cc or Cf, refused before collapsing here and in scripts/card_job.py, so both sides give the same
 * answer for every input.
 */
import { CONTROL } from './cardLink.js';

const JOB_ID = /^job_[A-Za-z0-9_-]{1,64}$/;
const PREP_DONE_MAX = 300;
const ASCII_SPACE = /[\t\n\v\f\r]/g;

export function servedJobId(v: unknown): string | null {
  return typeof v === 'string' && JOB_ID.test(v) ? v : null;
}

export function servedPrepDone(v: unknown): string | null {
  if (typeof v !== 'string' || CONTROL.test(v.replace(ASCII_SPACE, ' '))) return null;
  // one space between words (the whitespace sets differ only on characters refused above)
  const t = v.split(/\s+/u).filter(Boolean).join(' ');
  // lengths in code points, as Python's len() counts them
  if (!t || [...t].length > PREP_DONE_MAX) return null;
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
