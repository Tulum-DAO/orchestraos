"""A card's person-job fields (contract now-tray v1.6, person briefs step 4): job_id + prep_done.

A card that belongs to a person-job (intake-dev's person brief: one job = one card at most) carries

  job_id     the brief's job id, "job_" + a short token (intake-dev / postcall-dev: "job_" + sha1(...)[:12])
  prep_done  the "already done" summary: what the fleet prepared before asking, one line, at most PREP_DONE_MAX

The card creator sets them (`approval.py request --job-id --prep-done`); they are stored in the row's evidence
(evidence.job_id, evidence.prep_done) and served top-level on the card feeds, like the card's link (card_link.py):
approval.py's pending/history feed, the gateway's /approvals/{id} and /history as null when absent, and the
gateway's /pending-approvals ONLY on a card that has them (that list stays byte-identical for every other row).
A stored value that fails the rules below is served as null, never as it was written.
"""
import json
import re
import unicodedata

JOB_ID = re.compile(r"job_[A-Za-z0-9_-]{1,64}")
PREP_DONE_MAX = 300
_ASCII_SPACE = "\t\n\v\f\r"
_REFUSED = ("Cc", "Cf", "Zl", "Zp")   # control, invisible format (a right-to-left override), line/paragraph separators


def _refused(ch):
    return ch not in _ASCII_SPACE and unicodedata.category(ch) in _REFUSED


class JobError(ValueError):
    """A --job-id / --prep-done that a card may not carry."""


def served_job_id(v):
    """A stored job_id as served: the string when it is well formed, else None."""
    return v if isinstance(v, str) and JOB_ID.fullmatch(v) else None


def served_prep_done(v):
    """A stored prep_done as served: one line (whitespace runs collapsed), 1..PREP_DONE_MAX characters, else None.
    Any control, invisible format or line/paragraph separator character (the ASCII whitespace aside) refuses it, as
    api/src/lib/cardJob.ts does: str.split() and JS's \\s differ only on such characters, so both sides agree."""
    if not isinstance(v, str) or any(_refused(ch) for ch in v):
        return None
    t = " ".join(v.split())
    if not t or len(t) > PREP_DONE_MAX:
        return None
    return t


def from_args(job_id, prep_done):
    """{job_id?, prep_done?} to store in a new card's evidence, from `request --job-id / --prep-done`; {} for none.
    JobError on a malformed id, a prep_done that is empty or too long, or a prep_done with no job_id (it is the
    summary of a job's prep)."""
    out = {}
    if job_id is not None:
        if served_job_id(job_id) is None:
            raise JobError("--job-id must look like job_<letters/digits>, at most 68 characters")
        out["job_id"] = job_id
    if prep_done is not None:
        if job_id is None:
            raise JobError("--prep-done needs --job-id: it is what was already done for that job")
        t = served_prep_done(prep_done)
        if t is None:
            raise JobError(f"--prep-done must be one line of 1..{PREP_DONE_MAX} characters")
        out["prep_done"] = t
    return out


def _evidence(row):
    ev = row.get("evidence") if isinstance(row, dict) else None
    if isinstance(ev, str) and ev:
        try:
            ev = json.loads(ev)
        except ValueError:
            return None
    return ev if isinstance(ev, dict) else None


def row_job(row):
    """(job_id, prep_done) a card row is served with, each None when absent or malformed."""
    ev = _evidence(row) or {}
    return served_job_id(ev.get("job_id")), served_prep_done(ev.get("prep_done"))
