#!/usr/bin/env python3
"""card_reply_tripwire — daily count of replies to the operator that talk about a card with no full id (card chip).

The Stop hook hooks/card_reply_guard.py asks a seat to name the card when its reply refers to one. This is the
check that it worked: over the last --hours (default 24) of Claude transcripts, every turn the operator opened
(not mail, hook feedback or a quiet/ack turn) whose final reply refers to a card with no full id, or names a
short id, is a MISS. Target: 0. The report lists each miss (session, time, the sentence).

  python3 scripts/card_reply_tripwire.py                 # report on stdout
  python3 scripts/card_reply_tripwire.py --alarm-to gm   # also mail the report to a seat when there is a miss

Read-only on the transcripts. Uses the guard's own detection, so the two never disagree.
"""
import argparse
import glob
import importlib.util
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _guard():
    spec = importlib.util.spec_from_file_location("card_reply_guard", os.path.join(ROOT, "hooks", "card_reply_guard.py"))
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    return g


def _turns(path, since):
    """(opener, final reply, ts) for each main-chain turn in a transcript whose opener is at or after `since`."""
    g = _guard_mod
    opener, last, ts, first = None, None, None, True
    out = []
    try:
        fh = open(path, errors="ignore")
    except OSError:
        return out
    with fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("isSidechain"):
                continue
            m = d.get("message") or {}
            c = m.get("content")
            # A typed line, or a message with attachments (a list holding text and no tool result), opens a turn.
            if isinstance(c, list) and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
                c = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text") or None
            if d.get("type") == "user" and m.get("role") == "user" and isinstance(c, str):
                if opener is not None and last:
                    out.append((opener, last, ts, first))
                first = opener is None and not out
                opener, last, ts = c, None, d.get("timestamp")
            elif d.get("type") == "assistant":
                t = g._text_of(m)
                if t.strip():
                    last = t
    if opener is not None and last:
        out.append((opener, last, ts, first))
    return [t for t in out if str(t[2] or "") >= since]


def misses(projects_dir, hours, now=None):
    g = _guard_mod
    t = time.time() if now is None else now
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t - hours * 3600))
    found = []
    for path in sorted(glob.glob(os.path.join(projects_dir, "*", "*.jsonl"))):
        if os.path.getmtime(path) < t - hours * 3600:
            continue
        for opener, reply, ts, first in _turns(path, since):
            o = opener.lstrip()
            # mail, hook feedback, system wrappers, and a headless brief (the session's FIRST line "You are ...": a
            # review or a spawn's init; the same words later in a chat are the operator's)
            if (o.startswith(g.MACHINE_OPENERS) or o.strip() == g.ACK_CONTINUE or o.startswith(("<", "Stop hook"))
                    or (first and o.startswith("You are "))):
                continue
            if reply.lstrip().startswith(("{", "[{")):
                continue
            lines = [l.strip() for l in reply.strip().splitlines() if l.strip()]
            if lines and lines[-1] in g.QUIET_MARKERS:
                continue
            shorts = g.short_ids(reply)
            mention = g.refers_to_a_card(reply) and not g.FULL_ID.search(reply)
            if not shorts and not mention:
                continue
            what = ("short id " + ", ".join(shorts)) if shorts else next(
                (s.strip() for s in g.SENTENCE.split(g._prose(reply))
                 if g.CARD_REF.search(s) and not g.OTHER_CARD.search(s) and not g.UI_WORK.search(s)
                 and not g.FUTURE.search(s)), "a card with no id")
            found.append({"session": os.path.basename(path)[:8], "project": os.path.basename(os.path.dirname(path)),
                          "ts": ts, "what": " ".join(what.split())[:200]})
    return found


def report(found, hours):
    head = f"card reply tripwire: {len(found)} miss(es) in the last {hours} h (target 0)"
    return "\n".join([head] + [f"- {f['ts']} {f['project'][-30:]} {f['session']}: {f['what']}" for f in found[:50]])


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--projects", default=os.path.expanduser("~/.claude/projects"))
    ap.add_argument("--alarm-to", metavar="SEAT", help="mail the report to this seat when there is a miss")
    ap.add_argument("--from", dest="sender", default="card-tripwire")
    a = ap.parse_args(argv)
    found = misses(a.projects, a.hours)
    text = report(found, a.hours)
    print(text)
    if found and a.alarm_to:
        body = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"card-tripwire-{os.getpid()}.txt")
        with open(body, "w") as fh:
            fh.write(text + "\n")
        try:
            subprocess.run([sys.executable, os.path.join(ROOT, "msg_store.py"), "send", "--from", a.sender,
                            "--to", a.alarm_to, "--type", "status", "--priority", "low",
                            "--subject", text.splitlines()[0], "--body-file", body], check=False)
        finally:
            os.unlink(body)
    return 0


_guard_mod = _guard()

if __name__ == "__main__":
    sys.exit(main())
