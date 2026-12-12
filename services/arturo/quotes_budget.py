"""Keeping the quotes build bounded, resumable and observable (plan step 2, round 5).

Measured on the host (2026-12-02, 2 threads, nice 19, a 1-in-20 sample of the transcripts):
  - a full transcript scan is ~19 min; it ran again in every time-boxed slice, so it is cached per file signature
    (quotes_sources.ScanCache) and a resume reads only new or changed files;
  - candidate embeds ran at 4.0 rows/s untruncated and unsorted (one long text pads its whole batch), and at
    23.5 rows/s with every input cut to EMBED_CHARS of normalised text and each call sorted by length. MiniLM
    reads at most 256 wordpieces, so the cut loses nothing it would have used.

embed_bounded is the one door every embed goes through (machine refs, candidates, the quotes index). Budget is the
`--max-minutes` clock: Budget.check raises TimeBudget at a batch boundary, after the caller has committed what it
finished, so the next run resumes from there. Progress goes to stderr every PROGRESS_EVERY batches.
"""
import json
import os
import sys
import time

from services.arturo import quotes_store as qs

EMBED_CHARS = 1000             # normalised characters an embed input is cut to
EMBED_BATCH = 64               # rows per embed call: small sorted batches keep padding small
PROGRESS_EVERY = int(os.environ.get("QUOTES_PROGRESS_EVERY", "10"))
monotonic = time.monotonic     # the clock a Budget reads unless given one (tests replace it)


class TimeBudget(Exception):
    """The time budget ran out; raised at a batch boundary, after the work before it was committed."""

    def __init__(self, phase):
        super().__init__(phase)
        self.phase = phase


class Budget:
    def __init__(self, minutes=None, clock=None):
        self.clock = clock or (lambda: monotonic())
        self.deadline = None if minutes is None else self.clock() + float(minutes) * 60.0

    def check(self, phase):
        if self.deadline is not None and self.clock() >= self.deadline:
            raise TimeBudget(phase)


NO_BUDGET = Budget(None)


def embed_input(text):
    return qs.key_text(text)[:EMBED_CHARS]


def progress(phase, batch_no, rows, seconds, chars):
    if PROGRESS_EVERY > 0 and batch_no % PROGRESS_EVERY == 0:
        print(json.dumps({"phase": phase, "batch": batch_no, "rows": rows,
                          "rows_per_s": round(rows / seconds, 1) if seconds > 0 else None,
                          "mean_chars": round(chars / rows) if rows else 0}), file=sys.stderr, flush=True)


def embed_bounded(embed, texts, phase="embed", budget=NO_BUDGET):
    """Vectors for `texts`, in input order. Every input is cut to EMBED_CHARS of normalised text, the batch is
    embedded shortest first in EMBED_BATCH-row calls, and the budget is checked between calls."""
    inputs = [embed_input(t) for t in texts]
    order = sorted(range(len(inputs)), key=lambda i: (len(inputs[i]), i))
    out = [None] * len(inputs)
    for n, s in enumerate(range(0, len(order), EMBED_BATCH), 1):
        if n > 1:
            budget.check(phase)
        part = order[s:s + EMBED_BATCH]
        t0 = time.monotonic()
        vecs = embed([inputs[i] for i in part])
        for i, v in zip(part, vecs):
            out[i] = v
        progress(phase, n, len(part), time.monotonic() - t0, sum(len(inputs[i]) for i in part))
    return out
