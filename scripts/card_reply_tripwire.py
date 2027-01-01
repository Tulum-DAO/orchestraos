#!/usr/bin/env python3
"""card_reply_tripwire — daily count of replies to the operator that talk about a card with no full id (card chip), and
the weekly precision of the card attach decider (card guard v2).

MISSES. Over the last --hours (default 24) of Claude transcripts, every turn the operator opened (not mail, hook feedback
or a quiet/ack turn) whose final reply refers to a card with no full id, or names a short id. Since card guard v2 these
are no longer refused (hooks/card_reply_guard.py only logs them): the API attaches the card a reply is about
(api/src/services/card-attach.ts), so a miss is a reply that had to be decided, not a failure by itself. The report
lists each (session, time, the sentence), and counts the hook's own log lines (logs/card-reply-guard.jsonl).

PRECISION (weekly). Over the last --days (default 7) of <data>/logs/card-attach.jsonl (one row per decided reply):
  attaches       rows with outcome "attach" (a card rode on the reply);
  resolved       rows with outcome "resolved" (a short id in the text, resolved without a model call);
  skips          rows with outcome "skip", counted by reason (model-null, weak, no-candidates, full-id, quiet, off, ...);
  tokens         the prompt and completion tokens of every row that called a model;
  dismissed      an attached card the OPERATOR dismissed afterwards: its row (approval_requests, or questionnaires for a
                 qnr_ id) is status 'discarded' with discarded_at at or after the decision, and answered_by is the
                 operator or unset (an agent withdrawing its own card is not a dismissal);
  other-answered an attached card X where, within the same conversation turn, the operator answered a DIFFERENT card of
                 the decision's candidates and not X. "The same conversation turn" = from the decision until the next
                 decision row of the same seat (its next operator-opened reply), at most 30 minutes. "Answered" =
                 answered_at (submitted_at for a questionnaire) inside that span, answered_by the operator or unset.
  suspect        attaches that are dismissed or other-answered (each counted once); precision = 1 - suspect/attaches.
  right          attaches - suspect.
  missed         a SKIP row (it attached nothing) with candidates, where the operator answered one of those candidates
                 inside the same conversation turn (the span above): the chip it could have drawn (gm msg_68c9713c (b)).
  The headline: "attached N (right R), skipped S (missed M)"; S counts only skips that HAD candidates (a skip with
  none, e.g. no-candidates or off, could never have been missed; review r1 L6).
The section is read-only on the approvals store and prints "no card attach log" when the log is absent.

  python3 scripts/card_reply_tripwire.py                 # report on stdout
  python3 scripts/card_reply_tripwire.py --alarm-to gm   # also mail the report to a seat when there is a miss

Read-only on the transcripts. Uses the guard's own detection, so the two never disagree.
"""
import argparse
import glob
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime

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
            what = ("short id " + ", ".join(shorts)) if shorts else (g.flagged_sentence(reply) or "a card with no id")
            found.append({"session": os.path.basename(path)[:8], "project": os.path.basename(os.path.dirname(path)),
                          "ts": ts, "what": " ".join(what.split())[:200]})
    return found


def report(found, hours):
    head = f"card reply tripwire: {len(found)} miss(es) in the last {hours} h (target 0)"
    return "\n".join([head] + [f"- {f['ts']} {f['project'][-30:]} {f['session']}: {f['what']}" for f in found[:50]])


TURN_SPAN_S = 30 * 60


def _epoch(ts):
    """An ISO stamp (Z, +00:00, microseconds) as epoch seconds; None when it is not one."""
    if not isinstance(ts, str) or not ts:
        return None
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        from datetime import timezone
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def _read_log(path, since):
    rows = []
    try:
        with open(path, errors="ignore") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                t = _epoch(r.get("ts")) if isinstance(r, dict) else None
                if t is not None and t >= since:
                    r["_t"] = t
                    rows.append(r)
    except OSError:
        return None
    return rows


def _card_rows(db_path, ids):
    """{id: {"answered_at", "discarded_at", "status", "by"}} for the ids, from approval_requests / questionnaires."""
    out = {}
    if not ids or not db_path or not os.path.exists(db_path):
        return out
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return out
    try:
        for table, answered in (("approval_requests", "answered_at"), ("questionnaires", "submitted_at")):
            want = [i for i in ids if i.startswith("qnr_" if table == "questionnaires" else "apr_")]
            if not want:
                continue
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if not cols:
                continue
            by = "answered_by" if "answered_by" in cols else "NULL"
            disc = "discarded_at" if "discarded_at" in cols else "NULL"
            for i in range(0, len(want), 400):
                part = want[i:i + 400]
                q = (f"SELECT id, status, {answered}, {disc}, {by} FROM {table} WHERE id IN "
                     f"({','.join('?' * len(part))})")
                for rid, status, ans, dis, who in conn.execute(q, part):
                    out[rid] = {"status": status, "answered_at": _epoch(ans), "discarded_at": _epoch(dis), "by": who}
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return out


def _by_operator(row):
    return row.get("by") in (None, "", "operator")


def precision(log_path, db_path, days=7, now=None):
    """The weekly precision figures (see the module docstring for every definition). None when there is no log."""
    t = time.time() if now is None else now
    rows = _read_log(log_path, t - days * 86400)
    if rows is None:
        return None
    rows.sort(key=lambda r: r["_t"])
    attaches = [r for r in rows if r.get("outcome") == "attach" and r.get("card_id")]
    skips = Counter(str(r.get("reason") or "?") for r in rows if r.get("outcome") == "skip")
    skip_rows = [r for r in rows if r.get("outcome") == "skip"]
    ids = set()
    for r in attaches:
        ids.add(r["card_id"])
        ids.update(c for c in (r.get("candidates") or []) if isinstance(c, str))
    for r in skip_rows:
        ids.update(c for c in (r.get("candidates") or []) if isinstance(c, str))
    cards = _card_rows(db_path, sorted(ids))
    dismissed, other, answered, suspect = [], [], [], set()
    for k, a in enumerate(attaches):
        t0 = a["_t"]
        nxt = next((r["_t"] for r in rows if r["_t"] > t0 and r.get("agent") == a.get("agent")
                    and r.get("reason") != "off"), None)
        t_end = min(t0 + TURN_SPAN_S, nxt) if nxt is not None else t0 + TURN_SPAN_S
        x = cards.get(a["card_id"]) or {}
        if x.get("status") == "discarded" and (x.get("discarded_at") or 0) >= t0 and _by_operator(x):
            dismissed.append(a)
            suspect.add(k)
        x_ans = x.get("answered_at")
        x_answered_in_turn = x_ans is not None and t0 <= x_ans <= t_end and _by_operator(x)
        if x_ans is not None and x_ans >= t0 and _by_operator(x):
            answered.append(a)
        for c in a.get("candidates") or []:
            y = cards.get(c) or {}
            y_ans = y.get("answered_at")
            # (c == X never counts: X answered in the turn is x_answered_in_turn)
            if (y_ans is not None and t0 <= y_ans <= t_end and _by_operator(y)
                    and not x_answered_in_turn):
                other.append(dict(a, other_card=c))
                suspect.add(k)
                break
    missed = []
    for r in skip_rows:
        t0 = r["_t"]
        nxt = next((q["_t"] for q in rows if q["_t"] > t0 and q.get("agent") == r.get("agent")
                    and q.get("reason") != "off"), None)
        t_end = min(t0 + TURN_SPAN_S, nxt) if nxt is not None else t0 + TURN_SPAN_S
        for c in r.get("candidates") or []:
            y = cards.get(c) or {}
            y_ans = y.get("answered_at")
            if y_ans is not None and t0 <= y_ans <= t_end and _by_operator(y):
                missed.append(dict(r, answered_card=c))
                break
    return {
        "days": days, "rows": len(rows), "attaches": len(attaches),
        "right": len(attaches) - len(suspect), "skipped": sum(1 for r in skip_rows if r.get("candidates")),
        "missed": missed,
        "resolved": sum(1 for r in rows if r.get("outcome") == "resolved"),
        "skips": dict(skips.most_common()),
        "model_calls": sum(1 for r in rows if r.get("model")),
        "tokens_in": sum(int(r.get("tokens_in") or 0) for r in rows),
        "tokens_out": sum(int(r.get("tokens_out") or 0) for r in rows),
        "answered": len(answered), "dismissed": dismissed, "other": other, "suspect": len(suspect),
        "precision": (1 - len(suspect) / len(attaches)) if attaches else None,
    }


def precision_report(p):
    if p is None:
        return "card attach precision: no card attach log"
    prec = "n/a" if p["precision"] is None else f"{p['precision']:.0%}"
    skips = ", ".join(f"{k} {v}" for k, v in p["skips"].items()) or "none"
    lines = [f"card attach, last {p['days']} days: attached {p['attaches']} (right {p['right']}), "
             f"skipped {p['skipped']} (missed {len(p['missed'])})",
             f"card attach precision, last {p['days']} days: {p['attaches']} attached, precision {prec} "
             f"({p['suspect']} suspect: {len(p['dismissed'])} dismissed, {len(p['other'])} other card answered; "
             f"{p['answered']} attached cards answered)",
             f"- resolved short ids: {p['resolved']}; skips: {skips}",
             f"- model calls {p['model_calls']}, tokens {p['tokens_in']} in / {p['tokens_out']} out"]
    for a in p["dismissed"][:20]:
        lines.append(f"- dismissed: {a.get('ts')} {a.get('agent')} {a.get('card_id')}")
    for a in p["missed"][:20]:
        lines.append(f"- missed: {a.get('ts')} {a.get('agent')} skipped ({a.get('reason')}), "
                     f"answered {a.get('answered_card')}")
    for a in p["other"][:20]:
        lines.append(f"- other card answered: {a.get('ts')} {a.get('agent')} attached {a.get('card_id')}, "
                     f"answered {a.get('other_card')}")
    return "\n".join(lines)


def hook_log_count(path, hours, now=None):
    """(flagged, would_block) lines of the hook's own log (logs/card-reply-guard.jsonl) in the window."""
    t = time.time() if now is None else now
    rows = _read_log(path, t - hours * 3600) or []
    return len(rows), sum(1 for r in rows if r.get("would_block"))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--projects", default=os.path.expanduser("~/.claude/projects"))
    ap.add_argument("--alarm-to", metavar="SEAT", help="mail the report to this seat when there is a miss")
    ap.add_argument("--from", dest="sender", default="card-tripwire")
    ap.add_argument("--days", type=float, default=7, help="the precision section's window")
    ap.add_argument("--data", default=None, help="the data dir (default: the install's)")
    a = ap.parse_args(argv)
    data = a.data or _guard_mod._data_dir(None)
    found = misses(a.projects, a.hours)
    flagged, would = hook_log_count(os.path.join(data, "logs", "card-reply-guard.jsonl"), a.hours)
    db = os.environ.get("APPROVAL_DB_PATH") or os.path.join(data, "state", "tasks.db")
    text = "\n".join([report(found, a.hours),
                      f"- the hook logged {flagged} flagged repl(ies), {would} v1 would have blocked", "",
                      precision_report(precision(os.path.join(data, "logs", "card-attach.jsonl"), db, a.days))])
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
