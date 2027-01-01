"""One push per call with everything the owner said he would do on it (and what the others said they
would do), so no call promise is lost: rows with no agent offer never got a card before.

A plain to-do card (approval.py human-task, feature post_call_promises), never "want an agent?". The
agent-offer cards stay as they are; their rows are listed here with a note. Calls with no live promise
(only what others owe) get no push. Only calls first seen after the feature was switched on are pushed:
no backfill.

POSTCALL_PROMISE_PUSH: off (default) | shadow (render to <state>/promise-push/, send nothing) | live.
"""
import datetime as dt
import json
import os
import re

from . import extract, sources
from .effects import Effect, state_dir

FEATURE = "post_call_promises"
LIVE_STATUSES = ("open", "offered", "reply_offered", "handed")
DUE_HOUR = 21               # no stated date: the evening of the call's day
_GENERIC = re.compile(r"(?i)^(unknown\s+)?speaker[\s_]*\d+$")
_TURN = re.compile(r"^\*\*([^*\n]+)\*\*", re.M)


def mode():
    m = (os.environ.get("POSTCALL_PROMISE_PUSH") or "off").strip().lower()
    return m if m in ("shadow", "live") else "off"


def _location():
    try:
        loc = sources.shaw_location()
        return loc.get("tz") or "America/Cancun", loc.get("label") or loc.get("tz") or ""
    except (OSError, ValueError):
        return "America/Cancun", "Tulum"


def _when(ts, tz, label):
    from zoneinfo import ZoneInfo
    d = dt.datetime.fromtimestamp(ts, ZoneInfo(tz))
    return f"{d:%a %b} {d.day}, {d.hour % 12 or 12}:{d:%M} {'AM' if d.hour < 12 else 'PM'} {label}".rstrip()


# --------------------------------------------------------------------------- who

def other_speakers(transcript):
    """Named speakers in a transcript.md who are not the owner and not a recorder's generic label."""
    owner = extract._shaw_names()
    return {lab.strip() for lab in _TURN.findall(transcript or "")
            if not _GENERIC.match(lab.strip()) and extract.norm_name(lab) not in owner}


def resolve_person(rows, transcript, unknown):
    """Who an unnamed row on this call is: the one person on it besides the owner, counting the people
    the call's other rows name and the named speakers in its transcript. Distinct full names are distinct
    people ("Dana Reyes" / "Dana Whitfield"); a one-word label is the same person as a full name with that
    first name, but only when exactly one full name has it. None unless exactly one person: never a guess."""
    labels = list(dict.fromkeys([r.get("person") for r in rows if isinstance(r.get("person"), str)
                                 and r["person"].strip() and r["person"] != unknown]
                                + sorted(other_speakers(transcript))))
    full, short = {}, {}
    for lab in labels:
        n = extract.norm_name(lab)
        (full if len(n.split()) > 1 else short).setdefault(n, lab)
    people = list(full.values())
    for n, lab in short.items():
        if sum(f.split()[0] == n for f in full) != 1:
            people.append(lab)          # no full name, or several, with this first name: its own person
    return people[0] if len(people) == 1 else None


def _first(name):
    return (name or "").split()[0] if (name or "").split() else ""


def strip_person(text, person):
    """A line under a header that already names `person`: the name becomes "them"/"their", and the
    owner becomes "you"/"your"."""
    names = [n for n in dict.fromkeys([person, _first(person), "the counterpart", "counterpart"]) if n]
    alt = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    # A name followed by another capitalised word is part of a different proper name ("Lee Novak",
    # the account): left alone.
    out = re.sub(rf"(?i)\b(?:{alt})'s\b", "their", text)
    out = re.sub(rf"(?i)\b(?:{alt})\b(?!\s+(?-i:[A-Z]))", "them", out)
    out = re.sub(r"\bShaw's\b", "your", out)
    out = re.sub(r"\bShaw\b", "you", out)
    return out[:1].upper() + out[1:]


def _owed_line(text, person):
    """What someone else said they would do, after their name: "send you the music video"."""
    names = [n for n in dict.fromkeys([person, _first(person), "the counterpart", "counterpart"]) if n]
    alt = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    out = re.sub(rf"(?i)^(?:{alt})\s+(?:to\s+|will\s+)?", "", text.strip())
    out = re.sub(r"\bShaw's\b", "your", out)
    out = re.sub(r"\bShaw\b", "you", out)
    return out[:1].lower() + out[1:]


# --------------------------------------------------------------------------- the card

def _due(rows, call_ts, tz):
    """(due_ts ISO UTC, due_source): the earliest stated by-when, else DUE_HOUR on the call's day (an
    hour after the call when it ran later than that)."""
    from zoneinfo import ZoneInfo
    z = ZoneInfo(tz)
    stated = []
    for r in rows:
        try:
            stated.append(dt.datetime.fromisoformat(str(r.get("by_when") or "")).replace(tzinfo=z))
        except ValueError:
            pass
    if stated:
        d = min(stated)
        return d.astimezone(dt.timezone.utc).isoformat(timespec="seconds"), "the earliest date you gave"
    start = dt.datetime.fromtimestamp(call_ts, z)
    d = max(start.replace(hour=DUE_HOUR, minute=0, second=0, microsecond=0), start + dt.timedelta(hours=1))
    return d.astimezone(dt.timezone.utc).isoformat(timespec="seconds"), "no date given: the evening of the call"


def _names(people):
    if len(people) <= 2:
        return " and ".join(people)
    return f"{people[0]}, {people[1]} and {len(people) - 2} other{'s' if len(people) > 3 else ''}"


def render(call_id, title, call_ts, rows, *, transcript="", unknown="someone you mentioned", tz=None, label=None):
    """The push for one call, or None when it carries no live promise. `rows` are its register rows."""
    if tz is None or label is None:
        tz, label = _location()
    rows = list({r["id"]: r for r in rows}.values())       # one row reached by two sightings is listed once
    promised = [r for r in rows if r["direction"] == "promised" and r["status"] in LIVE_STATUSES]
    if not promised:
        return None
    owed = [r for r in rows if r["direction"] != "promised" and r["status"] == "open"]
    who = resolve_person(rows, transcript, unknown)
    day = _when(call_ts, tz, label).split(",")[0]
    fallback = f"the other person on your {day} call"

    def person(r):
        p = r.get("person")
        return p if isinstance(p, str) and p.strip() and p != unknown else (who or fallback)

    groups = {}
    for r in promised:
        groups.setdefault(person(r), []).append(r)
    due_ts, due_source = _due(promised, call_ts, tz)
    n = len(promised)
    heads = [p for p in groups if p != fallback] or ["the other person"]
    task = f"Your call with {_names(heads)}: {n} thing{'s' if n != 1 else ''} you said you'd do"
    if len(task) > 120:
        task = task[:119].rstrip() + "…"
    due_local = dt.datetime.fromisoformat(due_ts).timestamp()
    lines = [f"Due: {_when(due_local, tz, label)}", f"From \"{title}\", {_when(call_ts, tz, label)}"]
    for p, rs in groups.items():
        lines.append("")
        lines.append(f"{p[:1].upper() + p[1:]}:")
        for r in rs:
            note = " (an agent offer is waiting)" if r.get("card_id") and r["status"] == "offered" else ""
            lines.append(f"- {strip_person(' '.join(str(r['what']).split()), p)}{note}")
    if owed:
        lines += ["", "They said they'd do:"]
        for r in owed:
            p = person(r)
            lines.append(f"- {p[:1].upper() + p[1:]}: {_owed_line(' '.join(str(r['what']).split()), p)}")
    url = sources.recording_url(call_id)
    if url:
        lines += ["", "Open the recording: " + url]
    return {"call_id": call_id, "task": task, "summary": "\n".join(lines),
            "due_ts": due_ts, "due_source": due_source,
            "obligations": [r["id"] for r in promised + owed]}


# --------------------------------------------------------------------------- the sweep step

def _start(ledger):
    """The last call the ledger knew when pushes were switched on (its rowid, stamped on the first enabled
    sweep): only calls first seen after it are pushed. A rowid, not a time: a call seen the same second
    as the switch is still on the right side."""
    from .pipeline import _meta_get
    with ledger._conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        c.execute("INSERT INTO meta(k, v) VALUES('promise_push_after_rowid', "
                  "(SELECT COALESCE(MAX(rowid), 0) FROM calls)) ON CONFLICT(k) DO NOTHING")
    return int(_meta_get(ledger, "promise_push_after_rowid"))


def _call_rows(ledger, acct, reg, call_id):
    """The call's register rows, or None while one of its obligation writes is still on its way."""
    rows = []
    for e in ledger.effects():
        if e["kind"] != "obligation" or e["call_id"] != call_id:
            continue
        if e["state"] != "confirmed":
            return None
        row = acct.get(e["external_id"], path=reg)
        if row is not None and row["id"] not in {r["id"] for r in rows}:
            rows.append(row)
    return rows


def shadow_dir():
    return os.path.join(state_dir(), "promise-push")


def _shadow_path(call_id):
    return os.path.join(shadow_dir(), re.sub(r"[^A-Za-z0-9._-]", "_", call_id) + ".json")


def plan(ledger, adapter, *, calls=(), now):
    """Plan (live) or render (shadow) the push of every recorded call first seen since the start that
    has not had one. `calls` are the sweep's loaded calls (their transcripts name the speakers).
    Returns the call ids pushed or rendered."""
    from accountability import ledger as acct
    m = mode()
    if m == "off":
        return []
    after = _start(ledger)
    loaded = {c.call_id: c for c in calls}
    have = {e["effect_id"] for e in ledger.effects()}
    tz, label = _location()
    done = []
    with ledger._conn() as c:
        recorded = c.execute("SELECT call_id FROM calls WHERE status='recorded' AND rowid>? ORDER BY rowid",
                             (after,)).fetchall()
    for (cid,) in recorded:
        eid = f"promises:{cid}"
        if eid in have or (m == "shadow" and os.path.exists(_shadow_path(cid))):
            continue
        rows = _call_rows(ledger, acct, adapter.register_path, cid)
        if not rows:
            continue
        call = loaded.get(cid)
        ev = acct.evidence(rows[0]["id"], path=adapter.register_path)
        label_ev = next((e for e in ev if (e.get("source_ref") or "").startswith(cid)), {})
        title = call.title if call else str(label_ev.get("label") or "").removeprefix("Call: ")
        try:
            ts = _parse_ts(call.created_at) if call else float(label_ev.get("ts") or now)
        except ValueError:
            ts = now
        push = render(cid, title, ts, rows, transcript=call.transcript if call else "",
                      unknown=acct.UNKNOWN_PERSON, tz=tz, label=label)
        if push is None:
            continue
        if m == "shadow":
            os.makedirs(shadow_dir(), exist_ok=True)
            with open(_shadow_path(cid), "w") as f:
                json.dump(push, f, indent=1)
        else:
            ledger.plan(Effect(eid, "promises", push), call_id=cid)
        done.append(cid)
    if m == "live" and done:
        ledger.run_pending(adapter)
    return done


def _parse_ts(iso):
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
