#!/usr/bin/env python3
"""nudge_pane.py — the ONE safe way to type a line into a seat's pane.

    python3 scripts/nudge_pane.py <tmux-session> "<text>"

Why: `tmux send-keys -t S "<text>" Enter` in one call arrives as one burst; Claude Code
treats the burst as a paste and inserts the Enter as a literal newline, so the text sits in
the composer unsubmitted and the router then holds every message to that seat as not-idle
(2026-09-17: ios-watch-dev + oss-arturo-dev, 41 minutes). This helper sends the text, waits,
sends Enter SEPARATELY, re-captures, and exits non-zero if the line did not submit.

Refuses (exit 2) when a client is attached to the session (a human may be mid-read/mid-type)
unless --force, and when the composer already holds typed text that is not ours.
Prefer msg_store for anything durable; this is only the wake.

A headless seat's pane holds its supervisor, not a composer: its nudge goes through the gateway's
/agent-message (the supervisor's stdin), never into the pane. Same exit codes.

EXIT CODES: 0 submitted · 1 typed but not submitted · 2 refused on purpose · 3 NOT SENT
(the target could not be read or written — "cannot tell", never "fine").
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time


def tmux(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], capture_output=True, text=True)


def pane_readable(session: str) -> bool:
    """True when `tmux capture-pane` can read this target.

    An idle composer and an unreadable/absent pane can both look empty. Until this
    check existed, a failed capture could be mistaken for success. capture-pane
    failing is the observable that separates them (missing session, or a target
    tmux will not accept here).
    """
    return tmux("capture-pane", "-p", "-t", session).returncode == 0


def composer_line(session: str):
    """The composer's text ('' = an empty composer), or None when there is no composer to read: the
    capture failed, or no prompt line is on screen (a menu, a TUI still drawing). None is never
    'empty': nothing is typed into it, and a vanished prompt is no proof of a submit."""
    cap = tmux("capture-pane", "-p", "-t", session)
    if cap.returncode != 0:
        return None
    lines = [l for l in cap.stdout.splitlines() if "❯" in l or l.lstrip().startswith(">")]
    return lines[-1].split("❯", 1)[-1].strip() if lines else None


def composer_rows(session: str):
    """The composer as rows: the prompt row's text after the glyph, then each continuation row below it, the
    ones indented to exactly the column where the prompt row's text starts (a TUI that wraps a long line draws
    it so: Grok --minimal, 80 columns). The first row that is not so indented (a footer, a rule, a blank)
    ends it. None when there is no composer to read (as composer_line)."""
    cap = tmux("capture-pane", "-p", "-t", session)
    if cap.returncode != 0:
        return None
    lines = cap.stdout.splitlines()
    idx = [i for i, l in enumerate(lines) if "❯" in l or l.lstrip().startswith(">")]
    if not idx:
        return None
    row = lines[idx[-1]]
    head, _, first = row.partition("❯") if "❯" in row else ("", "", row)
    start = len(head) + (1 if "❯" in row else 0) + (len(first) - len(first.lstrip()))
    rows = [first.strip()]
    below = lines[idx[-1] + 1:]
    for n, l in enumerate(below):
        if len(l) > start and l[:start].strip() == "" and not l[start].isspace():
            rows.append(l[start:].rstrip())
        elif len(l) > start and l[:start + 1].strip() == "" and l.strip():
            rows.append("\x00" + l.strip())   # indented deeper than the text: not ours, so no match (review r4)
            break
        elif not l.strip():
            # a blank row (capture-pane trims it to ""): a person's draft can hold empty lines, so look past
            # the blanks; indented text after them is more of the composer, never ours (review r5)
            nxt = next((x for x in below[n + 1:] if x.strip()), "")
            if len(nxt) > start and nxt[:start].strip() == "":
                rows.append("\x00" + nxt.strip())
            break
        else:
            break
    return rows


def _shows_ours(session: str, text: str, line=None) -> bool:
    """The composer shows EXACTLY our text: on one row (is_ours), or wrapped over several (is_ours_wrapped).
    ``line``: the prompt row already read this step (composer_line), so the one-row case reads no more."""
    import inject_journal
    if line is None:
        line = composer_line(session)
    rows = composer_rows(session)
    if rows is not None and len(rows) > 1:   # more rows under the prompt row: all of them must be ours (grok r1:
        return inject_journal.is_ours_wrapped(rows, text)     # a person's row under an exact one-row nudge)
    return inject_journal.is_ours(line, text)


def attached(session: str) -> bool:
    out = tmux("list-clients", "-t", session)
    return out.returncode != 0 or bool(out.stdout.strip())     # cannot tell = attached (fail closed)


RC_NOT_SENT = 3     # another sender held the pane: nothing typed


def nudge(session: str, text: str, *, force: bool = False, settle: float = 0.6, dry_run: bool = False) -> int:
    """_nudge_unlocked under the ONE cross-process pane lock all typers share (pane_lock.py).
    Another typer holding the pane past 5 s -> RC_NOT_SENT (nothing typed; the
    caller nudges again next cycle). A headless seat: through the gateway (nudge_headless).
    dry_run reads and decides but types nothing and does not take the pane lock."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import gateway_deliver
    if gateway_deliver.headless_seat(session):
        if dry_run:
            print(f"nudge_pane: DRY RUN would queue for {session}'s CLI (headless): {text[:70]!r}")
            return 0
        return nudge_headless(session, text, force=force)
    if dry_run:
        return _nudge_unlocked(session, text, force=force, settle=settle, dry_run=True)
    try:
        import pane_lock
        with pane_lock.pane_lock(session, wait_s=5.0):
            return _nudge_unlocked(session, text, force=force, settle=settle, dry_run=False)
    except pane_lock.PaneBusy:
        print(f"nudge_pane: another sender holds {session}'s pane lock; NOT SENT", file=sys.stderr)
        return RC_NOT_SENT


def nudge_headless(session: str, text: str, *, force: bool = False, deliver=None) -> int:
    """The gateway's /agent-message for a headless seat: 0 queued for its CLI, 2 refused (busy, a held question),
    RC_NOT_SENT when the gateway could not be reached. Nothing is typed into the pane."""
    import gateway_deliver
    r = (deliver or gateway_deliver.deliver)(session, text, source="mail", force=force, actor="automation:nudge-pane")
    if r["delivered"]:
        print(f"nudge_pane: queued for {session}'s CLI (headless): {text[:70]!r}")
        return 0
    if r["status"] == 0:
        print(f"nudge_pane: gateway not reachable for {session} ({r['reason']}); NOT SENT", file=sys.stderr)
        return RC_NOT_SENT
    print(f"nudge_pane: {session} refused the nudge ({r['reason']}); NOT SENT", file=sys.stderr)
    return 2


def _nudge_unlocked(session: str, text: str, *, force: bool = False, settle: float = 0.6, dry_run: bool = False) -> int:
    # Unreadable/absent is RC_NOT_SENT ("cannot tell"), not a purposeful refusal (2)
    # and never a submit (0). composer_line() is None or "" in both idle and failed-capture cases.
    if not pane_readable(session):
        print(f"nudge_pane: cannot read {session} (no such pane, or tmux rejects this target here); "
              f"NOT SENT (rc={RC_NOT_SENT})", file=sys.stderr)
        return RC_NOT_SENT
    if attached(session) and not force:
        print(f"nudge_pane: a client is attached to {session}; refusing (use --force if you own that client)", file=sys.stderr)
        return 2
    before = composer_line(session)
    if before is None:
        print(f"nudge_pane: no composer on {session}'s screen (or it could not be read); refusing", file=sys.stderr)
        return 2
    if before:
        # ANY text in the composer refuses: typing would append to it. (A substring of our nudge
        # used to pass, which could be a person's draft or a menu row such as "1. Yes".)
        print(f"nudge_pane: composer of {session} already holds text {before[:60]!r}; refusing", file=sys.stderr)
        return 2
    rows = composer_rows(session)
    if rows is not None and any(rows[1:]):
        # an empty prompt row with a person's text under it (a draft whose first line is empty): refuse too
        print(f"nudge_pane: composer of {session} holds text below its prompt row; refusing", file=sys.stderr)
        return 2
    if dry_run:
        print(f"nudge_pane: DRY RUN would type into {session}")
        return 0
    import inject_journal                        # typed-not-entered row; no row, no typing
    try:
        inject_journal.record(session, text, text[:40])
    except OSError as e:
        print(f"nudge_pane: journal write failed for {session}: {e}; NOT SENT", file=sys.stderr)
        return RC_NOT_SENT
    typed = tmux("send-keys", "-t", session, text)
    if typed.returncode != 0:
        inject_journal.clear(session)
        print(f"nudge_pane: send-keys failed for {session}; NOT SENT", file=sys.stderr)
        return RC_NOT_SENT
    try:
        inject_journal.mark_typed(session)       # only a typed row may get a reconcile Enter
    except OSError:
        pass
    time.sleep(settle)
    # The FIRST Enter too only on our own text: the composer must show exactly our nudge, on one row or
    # wrapped over several. A menu that came up, or anything else, gets no Enter; the row stays as evidence.
    if not _shows_ours(session, text):
        print(f"nudge_pane: {session}'s composer does not show our nudge after typing; no Enter", file=sys.stderr)
        return 1
    tmux("send-keys", "-t", session, "Enter")
    for _ in range(3):
        time.sleep(1.5)
        if not pane_readable(session):
            print(f"nudge_pane: {session} became unreadable after the write; "
                  f"CANNOT CONFIRM — reporting NOT SENT rather than assuming delivery", file=sys.stderr)
            return RC_NOT_SENT
        line = composer_line(session)
        if line == "":                       # an EMPTY composer is the only proof of a submit; other
            inject_journal.clear(session)    # text there (a menu, someone's words) proves nothing
            print(f"nudge_pane: submitted to {session}: {text[:70]!r}")
            return 0
        if not _shows_ours(session, text, line):
            break                            # not EXACTLY our text: never press Enter on it
        tmux("send-keys", "-t", session, "Enter")          # bare retry, never re-send text
    # CLEAR-OWN (gm msg_2291dee3): a nudge is machine text its caller re-sends next cycle, so our own
    # unsubmitted nudge is cleared (C-u, verified) instead of left in the composer. Only when the
    # composer holds exactly OUR text and no client is attached; anything else is never touched.
    if not attached(session) and _shows_ours(session, text):
        tmux("send-keys", "-t", session, "C-u")
        time.sleep(0.5)
        if composer_line(session) == "":
            inject_journal.clear(session)
            print(f"nudge_pane: {session} did not submit; cleared our own nudge (re-sent next cycle)",
                  file=sys.stderr)
            return 1
    print(f"nudge_pane: {session} did not submit; text still in composer", file=sys.stderr)
    return 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("session")
    ap.add_argument("text")
    ap.add_argument("--force", action="store_true", help="nudge even if a client is attached")
    ap.add_argument("--dry-run", action="store_true", help="read the composer, print the decision, type nothing")
    ns = ap.parse_args(argv)
    return nudge(ns.session, ns.text, force=ns.force, dry_run=ns.dry_run)


if __name__ == "__main__":
    sys.exit(main())
