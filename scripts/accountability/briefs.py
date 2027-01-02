"""Person briefs: one short, stakes-ranked view per person (gm design 2027-01-01, section 4).

The promise is the register's unit of record; the person is Shaw's unit of attention. One
`person_brief` row per canonical person_key (persons.py) with an open row:

  relationship (+ source), stakes_score, next_touch_at/kind, headline (<= 90 chars, the top job),
  jobs[]     one per deliverable: rows that share a card are one job (postcall's offer_groups pass
             points every member of a group at the survivor card); state prep|ready|needs_you|parked,
  only_you[] what only Shaw can do (a call-back, a payment, a meeting): reminders, never cards,
  owed[]     what the other person owes him,
  recent[]   the last 3 events (call, message, delivered work), labels and dates only,
  counts     {promised, asked, owed, done_7d},
  card_ids[] every card_id / result_card_id on the person's live rows, UNCAPPED (the tray folds a
             person's pending cards into their one row; jobs[] is capped, so its card_id can't).

refresh() recomputes every person whose rows changed (a fingerprint over the rows, their stakes and
evidence count) and drops briefs for people with nothing open; seen() only stamps last_seen_by_shaw_at
(None for an unknown key). No excerpts are stored: `what` / `offer` paraphrases and labels only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional

try:
    from . import ledger, persons, recording_close, stakes, wording
except ImportError:  # run as a script
    import ledger, persons, recording_close, stakes, wording  # type: ignore

HEADLINE_CHARS = 90
LIST_CAP = 5   # a brief shows at most this many jobs / only-you / owed items; counts carry the totals
DONE_WINDOW_S = 7 * 86400
LIVE = ("open", "offered", "declined", "handed", "delivered", "reply_offered")

SCHEMA = """
CREATE TABLE IF NOT EXISTS person_brief (
  person_key           TEXT PRIMARY KEY,
  display_name         TEXT NOT NULL,
  person_id            TEXT,
  relationship         TEXT NOT NULL DEFAULT 'other',
  relationship_source  TEXT,
  stakes_score         REAL NOT NULL DEFAULT 0,
  next_touch_at        INTEGER,
  next_touch_kind      TEXT,
  headline             TEXT NOT NULL DEFAULT '',
  why                  TEXT NOT NULL DEFAULT '',
  jobs                 TEXT NOT NULL DEFAULT '[]',
  only_you             TEXT NOT NULL DEFAULT '[]',
  owed                 TEXT NOT NULL DEFAULT '[]',
  recent               TEXT NOT NULL DEFAULT '[]',
  counts               TEXT NOT NULL DEFAULT '{}',
  card_ids             TEXT NOT NULL DEFAULT '[]',
  fingerprint          TEXT,
  refreshed_at         INTEGER NOT NULL,
  last_seen_by_shaw_at INTEGER
);
CREATE INDEX IF NOT EXISTS person_brief_rank ON person_brief(stakes_score DESC);
CREATE TABLE IF NOT EXISTS person_row_class (
  obligation_id TEXT PRIMARY KEY,
  only_you      INTEGER NOT NULL,
  source        TEXT NOT NULL,
  at            INTEGER NOT NULL
);
-- A nudge Shaw could send about an overdue owed row (postcall nudge.py); shown as "draft ready", never sent.
CREATE TABLE IF NOT EXISTS nudge_draft (
  obligation_id  TEXT PRIMARY KEY,
  text           TEXT,
  source         TEXT NOT NULL,
  prompt_version TEXT,
  attempts       INTEGER NOT NULL DEFAULT 0,
  at             INTEGER NOT NULL
);
"""

ONLY_YOU_Q = {"only_you": {
    "type": "noul",
    "instructions": ("`task` is on the owner's list. Can ONLY the owner himself do it: call or meet someone, "
                     "pay someone, show up somewhere, make a personal decision, or send something only he "
                     "has? Research, drafting, data pulls, building pages, writing a reply for him to send "
                     "are NOT only-him (an agent can prepare those)."),
    "criteria": {"true": "only the owner can do it", "false": "an agent could do or prepare it"}}}


# Only Shaw can be in the room, on the line, or pay: these never need a model to say so.
_ONLY_YOU_RE = re.compile(
    r"^(?:talk|call|phone|facetime|meet|join|attend|hold|have (?:a |the )?(?:call|chat|dinner|lunch|coffee|meeting)"
    r"|hop (?:on|into)|get on|jump on|schedule and join|show up|go to|visit|drive|pick up|drop off|pay|wire"
    r"|venmo|transfer|sign|confirm (?:your |his )?availability|catch up|reconnect)\b", re.I)


def only_you_rule(what: str) -> bool:
    return bool(_ONLY_YOU_RE.match((what or "").strip()))


def connect(path: Optional[str] = None):
    con = stakes.connect(path)
    con.executescript(SCHEMA)
    if "priority" not in {r[1] for r in con.execute("PRAGMA table_info(stakes)")}:
        # a human-ranked stakes hint (e.g. gm's email sweep "waiting on Shaw, ranked by stakes"); 0 = none
        ledger._add_column(con, "stakes", "priority", "INTEGER NOT NULL DEFAULT 0")
    have = {r[1] for r in con.execute("PRAGMA table_info(obligations)")}
    for col in ("job_id", "job_deliverable"):   # postcall-dev writes these when it groups rows into one job
        if col not in have:
            ledger._add_column(con, "obligations", col, "TEXT")
    brief_cols = {r[1] for r in con.execute("PRAGMA table_info(person_brief)")}
    if "why" not in brief_cols:
        ledger._add_column(con, "person_brief", "why", "TEXT NOT NULL DEFAULT ''")
    if "card_ids" not in brief_cols:
        ledger._add_column(con, "person_brief", "card_ids", "TEXT NOT NULL DEFAULT '[]'")
    persons.ensure(con)
    return con


# --------------------------------------------------------------------------- pieces

# The owner's own brief (gm msg_5cbd3b0b): his prep results, only-you items and owed rows that name no
# counterpart yet (personal research, rentals) gather under one key, ranked like any person. Writers
# keep the row's own person fields; the regrouping happens here.
OWNER_KEY = "you"
OWNER_DISPLAY = "You"


def _owner_row(r: Dict[str, Any], only_you: Dict[str, int]) -> bool:
    """An unattributed row that is his: only he can do it, someone owes it to him (until attributed), or
    prep work came back with no card."""
    return (bool(only_you.get(r["id"])) or r["direction"] == "owed"
            or (r["status"] in ("delivered", "reply_offered") and not r.get("result_card_id")
                and bool(r.get("result_ref"))))


def _job_state(statuses: List[str], has_agent: bool) -> str:
    if "delivered" in statuses or "reply_offered" in statuses:
        return "ready"            # the work is back and waits on his look
    if "handed" in statuses:
        return "prep"             # an agent is on it
    if all(s == "declined" for s in statuses):
        return "parked"           # he said "not now"
    return "needs_you" if has_agent else "needs_owner"


# A clock time only when a person or a meeting set it; an inferred due (relationship default, nudge) or a
# system-set by_when shows the day alone: "8:58 pm" would be invented precision (gm msg_bd5dcc43).
_TIMED_SOURCES = ("before_meeting", "named_date", "shaw_promise")


def _when(due: Optional[int], now: int, source: Optional[str] = None) -> Optional[str]:
    """Absolute, never relative ("due Fri Jan 2", "was due Dec 30"): stored text must not go stale
    ("tomorrow" is wrong the next day). None once a week gone."""
    from datetime import datetime
    if not due or due < now - stakes.STALE_INFERRED_S:
        return None
    d = datetime.fromtimestamp(due, stakes.tz())
    day = d.strftime("%a %b %-d")
    timed = source in _TIMED_SOURCES and not (d.hour == stakes.END_OF_DAY_H and d.minute == 0)
    at = f" {stakes._hm(due)}" if timed else ""
    return f"was due {d.strftime('%b %-d')}" if due < now else f"due {day}{at}"


def _score(r: Dict[str, Any], now: int) -> float:
    """The row's stakes x urgency (stakes._rank_key); a stale row (due long gone, no fresh signal) counts
    a third: it belongs in the "Old backlog", not in the headline. A human-ranked priority adds on top."""
    s = float(-stakes._rank_key(r, now)[0])
    s = s / 3 if stakes.is_stale(r, now) else s
    return s + 6 * (r.get("priority") or 0)   # a human ranking outranks any inferred urgency


STATE_BONUS = {"ready": 4, "prep": 3, "needs_you": 1, "needs_owner": 0, "parked": -100}


def _worded(r: Dict[str, Any], evidence: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    """The row as the owner reads it: a relative day word pinned against the row's first sighting (rows
    stored before record() pinned them), and his own name as you/your. The register is not changed."""
    ts = [e["ts"] for e in evidence.get(r["id"], []) if e.get("ts")]
    anchor = min(ts) if ts else r.get("created_at")
    out = dict(r)
    for col in ("what", "job_deliverable"):
        if out.get(col):
            out[col] = wording.second_person(wording.absolutize(out[col], anchor, stakes.tz().key)[0])
    return out
# an evidence row with no label never reaches the owner as a blank line
_EMPTY_LABEL = {"due": "due date updated"}


def _spoke(rs: List[Dict[str, Any]], spoke: Dict[str, int]) -> Optional[str]:
    """"you spoke with Kit on Dec 28": the latest recorded call that did not prove a row's topic."""
    hits = [(spoke[r["id"]], r) for r in rs if spoke.get(r["id"])]
    if not hits:
        return None
    ts, r = max(hits, key=lambda h: h[0])
    first = (r.get("person") or "them").split()[0]
    day = datetime.fromtimestamp(ts, stakes.tz())
    return f"you spoke with {first} on {day.strftime('%b')} {day.day}"


def build(key: str, rows: List[Dict[str, Any]], *, now: int, evidence: Dict[str, List[Dict[str, Any]]],
          only_you: Dict[str, int], meetings: List[Dict[str, Any]], people_ids: Dict[str, str],
          done_7d: int = 0, third_party: Optional[set] = None, role: Optional[str] = None,
          drafts: Optional[Dict[str, str]] = None, spoke: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    """One brief from the person's live rows (already joined with stakes). `drafts`: nudge text by row id."""
    third_party = third_party or set()
    drafts = drafts or {}
    rows = [_worded(r, evidence) for r in rows]
    spoke = spoke or {}
    live = [r for r in rows if r["status"] in LIVE and not r.get("fyi")]
    names = [r["person"] for r in live if r["id"] not in third_party] or [_title_key(key)]
    display = max(names, key=lambda n: (len(n.split()), len(n)))
    rel = next((r["relationship"] for r in sorted(live, key=lambda r: r.get("relationship_source") != "people_db")
                if r.get("relationship") and r["relationship"] != "other"), "other")
    rel_src = next((r.get("relationship_source") for r in live if r.get("relationship") == rel), None)
    for r in live:
        r["relationship"] = r.get("relationship") or rel

    owed = [r for r in live if r["direction"] == "owed"]
    mine = [r for r in live if r["direction"] != "owed"]
    # A declined row marked only-you is his own move though it keeps its card and seat (issue #1043 item 3).
    yours = [r for r in mine if only_you.get(r["id"]) == 1
             and (r["status"] == "declined" or (not r.get("card_id") and not r.get("owning_agent")))]
    work = [r for r in mine if r not in yours]

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for r in work:   # postcall's job_id first (a prep job has no card), then a shared card, else the row
        groups.setdefault(r.get("job_id") or r.get("card_id") or r["id"], []).append(r)
    jobs = []
    for jid, rs in groups.items():
        rs.sort(key=lambda r: stakes._rank_key(r, now))
        lead = rs[0]
        dues = [r["due_at"] for r in rs if r.get("due_at")]
        due = min(dues) if dues else None
        due_row = next((r for r in rs if r.get("due_at") == due), lead)
        agent = next((r["owning_agent"] for r in rs if r.get("owning_agent")), None)
        jobs.append({
            "job_id": jid if jid.startswith("job_") else "job_" + hashlib.sha1(f"{key}|{jid}".encode()).hexdigest()[:12],
            "deliverable": next((r["job_deliverable"] for r in rs if r.get("job_deliverable")), lead["what"]), "owning_agent": agent,
            "state": _job_state([r["status"] for r in rs], bool(agent)),
            "due_at": due, "due_why": due_row.get("due_why") if due else None,
            "_due_source": due_row.get("due_source") if due else None,
            "row_ids": [r["id"] for r in rs], "card_id": lead.get("card_id"),
            **({"third_party": lead["person"]} if lead["id"] in third_party else {}),
            **({"context": _spoke(rs, spoke)} if _spoke(rs, spoke) else {}),
            "score": max(_score(r, now) for r in rs) + min(len(rs) - 1, 3)
                     + STATE_BONUS[_job_state([r["status"] for r in rs], bool(agent))],
        })
    jobs.sort(key=lambda j: (-j["score"], j["due_at"] or 1 << 62))

    def item(r):
        it = {"row_id": r["id"], "what": r["what"], "due_at": r.get("due_at"),
              "when": _when(r.get("due_at"), now, r.get("due_source"))}
        if r["id"] in third_party:
            it["third_party"] = r["person"]       # "someone Dana mentioned"
        if r["direction"] == "owed" and r["status"] == "open" and drafts.get(r["id"]):
            it["draft"] = drafts[r["id"]]         # "draft ready": a nudge he can send himself
        if _spoke([r], spoke):                    # a recorded call with them; the topic not proven
            it["context"] = _spoke([r], spoke)
        return it

    events = []
    for r in rows:
        for e in evidence.get(r["id"], []):
            if e.get("ts"):
                label = (e.get("label") or "").strip() or _EMPTY_LABEL.get(e.get("source"), r["what"])
                events.append({"at": e["ts"], "kind": _kind(e["source"]), "label": label[:80]})
        if r["status"] in ("delivered", "reply_offered", "done") and r.get("result_ref"):
            events.append({"at": r["updated_at"], "kind": "delivered", "label": r["what"][:80]})
    seen_ev, recent = set(), []
    for ev in sorted(events, key=lambda e: -e["at"]):
        sig = (ev["kind"], ev["label"])
        if sig not in seen_ev:
            seen_ev.add(sig)
            recent.append(ev)
        if len(recent) == 3:
            break

    touches = []
    mt = stakes.next_meeting_with(display, meetings)
    if mt:
        touches.append((mt["start"], "meeting"))
    for r in mine:
        if r.get("due_at") and r["due_at"] >= now - 86400:
            touches.append((r["due_at"], "call" if only_you.get(r["id"]) == 1 else "due"))
    nxt = min(touches) if touches else (None, None)

    top = next((j for j in jobs if j["state"] != "parked"), None)
    if top:
        head, w = top["deliverable"], _when(top["due_at"], now, top.get("_due_source"))
        tail = {"ready": "ready for you", "prep": f"{_agent_label(top['owning_agent'])} on it",
                "needs_you": "say yes to start"}.get(top["state"], "")
        lead_row = next(r for r in live if r["id"] == top["row_ids"][0])
    elif yours:
        head, w, tail, lead_row = (yours[0]["what"], _when(yours[0].get("due_at"), now, yours[0].get("due_source")),
                                   "only you", yours[0])
    elif owed:
        head, w, tail, lead_row = f"waiting on them: {owed[0]['what']}", None, "", owed[0]
    else:
        head, w, tail, lead_row = "", None, "", None
    headline = _clip(wording.second_person(head), "".join(f" · {x}" for x in (tail, w) if x))
    why = wording.second_person(_why(_why_rel(rel, role), lead_row, evidence, w, now) if lead_row
                                else _why_rel(rel, role))
    for ev in recent:
        ev["label"] = wording.second_person(ev["label"])

    return {
        "person_key": key, "display_name": display, "person_id": people_ids.get(key),
        "relationship": rel, "relationship_source": rel_src,
        "stakes_score": max([j["score"] for j in jobs if j["state"] != "parked"]
                            + [_score(r, now) for r in yours] + [0.0]),
        "next_touch_at": nxt[0], "next_touch_kind": nxt[1], "headline": headline, "why": why,
        "role": role,
        "jobs": [{k: v for k, v in j.items() if k not in ("score", "_due_source")} for j in jobs[:LIST_CAP]],
        "only_you": [item(r) for r in sorted(yours, key=lambda r: r.get("due_at") or 1 << 62)][:LIST_CAP],
        "owed": [item(r) for r in owed][:LIST_CAP],
        "recent": recent,
        "card_ids": sorted({c for r in live for c in (r.get("card_id"), r.get("result_card_id")) if c}),
        "counts": {"promised": sum(r["direction"] == "promised" for r in live),
                   "asked": sum(r["direction"] == "asked" for r in live),
                   "owed": len(owed), "done_7d": done_7d,
                   "jobs": len(jobs), "only_you": len(yours)},
    }


def _agent_label(seat: Optional[str]) -> str:
    return {"pm-intentmagic": "IntentMagic agent"}.get(seat or "", "an agent")


def _why_rel(rel: str, role: Optional[str]) -> str:
    return f"{rel} ({role})" if role else rel


def _why(rel: str, row: Dict[str, Any], evidence: Dict[str, List[Dict[str, Any]]], when: Optional[str],
         now: int) -> str:
    """"client · due Thu · you promised on Tue's call": relationship, due, and where it came from."""
    from datetime import datetime
    evs = sorted((e for e in evidence.get(row["id"], []) if e.get("ts")), key=lambda e: e["ts"])
    said = [e for e in evs if _kind(e["source"]) in ("call", "message", "email")]
    evs = said or evs   # a due-date fix or a fleet update is not where the ask was said
    src = ""
    if evs:
        e = evs[-1]   # the latest sighting: the ask as last stated
        d = datetime.fromtimestamp(e["ts"], stakes.tz())
        place = _kind(e["source"])
        verb = {"promised": "you promised", "asked": "they asked", "owed": "they owe you"}[row["direction"]]
        src = f"{verb} in a {d.strftime('%b %-d')} {place}" if place in ("message", "email") else \
            f"{verb} on the {d.strftime('%b %-d')} call" if place == "call" else f"{verb} ({d.strftime('%b %-d')})"
    return " · ".join(x for x in (rel, when or "no date", src) if x)


def _title_key(key: str) -> str:
    return " ".join(w.capitalize() for w in key.split())


def _kind(source: str) -> str:
    s = source or ""
    return ("call" if s.startswith("postcall") else "message" if s.startswith("intake")
            else "email" if s.startswith("email") else "update")


def _clip(text: str, tail: str) -> str:
    room = HEADLINE_CHARS - len(tail)
    t = " ".join((text or "").split())
    if len(t) > room:
        t = t[:room - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return t + tail


def _fingerprint(rows: List[Dict[str, Any]], ev_counts: Dict[str, int], only_you: Dict[str, int], stamp: str,
                 extra: Any = None) -> str:
    """Every input build() reads: the rows (+ stakes), evidence counts, only-you marks, `extra` (role,
    placements, people id, meetings) and the hour: urgency moves with the clock, so a brief is rebuilt
    at least hourly."""
    h = hashlib.sha256((stamp + json.dumps(extra, sort_keys=True, default=str)).encode())
    for r in sorted(rows, key=lambda r: r["id"]):
        # every column the brief is built from (row + stakes: priority, fyi, money, blocked, due source...)
        h.update(json.dumps([sorted(r.items()), ev_counts.get(r["id"], 0), only_you.get(r["id"])],
                            default=str).encode())
    return h.hexdigest()[:16]


# --------------------------------------------------------------------------- only-you classification

def classify_only_you(decide: Optional[Callable], path: Optional[str] = None, now: Optional[int] = None,
                      limit: int = 400) -> Dict[str, int]:
    """One Jev question per live row not yet classed (promised/asked, no card, no agent). Cached forever."""
    now = int(now if now is not None else time.time())
    con = connect(path)
    counts = {"asked": 0, "only_you": 0, "errors": 0}
    try:
        marks = ",".join("?" * len(LIVE))
        todo = con.execute(
            f"SELECT o.id, o.person, o.what FROM obligations o LEFT JOIN person_row_class c ON c.obligation_id=o.id"
            f" WHERE o.status IN ({marks}) AND o.direction!='owed' AND c.obligation_id IS NULL"
            " AND o.card_id IS NULL AND o.owning_agent IS NULL LIMIT ?", (*LIVE, limit)).fetchall()
        for r in todo:
            if only_you_rule(r["what"]):
                with con:
                    con.execute("INSERT OR REPLACE INTO person_row_class (obligation_id, only_you, source, at)"
                                " VALUES (?,?,?,?)", (r["id"], 1, "rule", now))
                counts["only_you"] += 1
                continue
            if decide is None:
                continue
            try:
                a = decide({"task": r["what"], "person": r["person"]}, ONLY_YOU_Q)["answers"]["only_you"]
            except Exception:
                counts["errors"] += 1
                continue
            yes = 1 if a.get("noul", 0) >= 0.7 else 0
            with con:
                con.execute("INSERT OR REPLACE INTO person_row_class (obligation_id, only_you, source, at)"
                            " VALUES (?,?,?,?)", (r["id"], yes, "jev", now))
            counts["asked"] += 1
            counts["only_you"] += yes
    finally:
        con.close()
    return counts


# --------------------------------------------------------------------------- sweep

def refresh(now: Optional[int] = None, path: Optional[str] = None, *, keys: Optional[Iterable[str]] = None,
            people: Optional[List[Dict[str, Any]]] = None, ics: Optional[str] = None,
            force: bool = False) -> Dict[str, int]:
    """Recompute briefs whose rows changed; drop briefs for people with nothing open.
    Unattributed rows get no person brief (they wait in persons.unattributed_queue), except the owner's own:
    only-you items, owed rows and prep results back with no card gather on the owner brief (OWNER_KEY)."""
    now = int(now if now is not None else time.time())
    people = stakes._people_live() if people is None else people
    meetings = stakes.meetings(stakes._ics_live() if ics is None else ics, now=now)
    ids = stakes._person_ids(people)
    day = stakes._today(now)
    con = connect(path)
    out = {"written": 0, "unchanged": 0, "dropped": 0}
    try:
        q = ("SELECT o.id, o.person, o.person_key, o.what, o.direction, o.kind, o.owning_agent, o.offer, o.status,"
             " o.job_id, o.job_deliverable,"
             " o.card_id, o.result_card_id, o.result_ref, o.created_at, o.updated_at, s.relationship,"
             " s.relationship_source, s.money_amount, s.money_note, s.money_kind, s.blocked, s.due_at, s.due_source, s.due_why, s.priority,"
             " COALESCE(s.fyi,0) AS fyi FROM obligations o LEFT JOIN stakes s ON s.obligation_id=o.id")
        by_key: Dict[str, List[Dict[str, Any]]] = {}
        for r in con.execute(q):
            by_key.setdefault(r["person_key"], []).append(dict(r))
        only_you = dict(con.execute("SELECT obligation_id, only_you FROM person_row_class").fetchall())
        drafts = dict(con.execute("SELECT obligation_id, text FROM nudge_draft WHERE text IS NOT NULL").fetchall())
        spoke = recording_close.spoke_lines(path)
        for k in [k for k in by_key if persons.unattributed(k)]:
            mine = [r for r in by_key[k] if _owner_row(r, only_you)]
            if mine:
                by_key.setdefault(OWNER_KEY, []).extend(mine)
                by_key[k] = [r for r in by_key[k] if not _owner_row(r, only_you)]
        placed = {r[0] for r in con.execute("SELECT obligation_id FROM person_placement WHERE third_party=1")}
        roles = dict(con.execute("SELECT person_key, role FROM person_note").fetchall())
        ev_all: Dict[str, List[Dict[str, Any]]] = {}
        for e in con.execute("SELECT obligation_id, source, label, ts FROM evidence"):
            ev_all.setdefault(e["obligation_id"], []).append(dict(e))
        old = {r["person_key"]: r["fingerprint"] for r in con.execute("SELECT person_key, fingerprint FROM person_brief")}
        meet_sig = hashlib.sha256(json.dumps(meetings, sort_keys=True, default=str).encode()).hexdigest()[:16]
        want = set(keys) if keys is not None else None
        live_keys = set()
        with con:
            for key, rows in by_key.items():
                if persons.unattributed(key):
                    continue
                live = [r for r in rows if r["status"] in LIVE and not r["fyi"]]
                if not live:
                    continue
                live_keys.add(key)
                if want is not None and key not in want:
                    continue
                recent_rows = [r for r in rows if r["status"] in LIVE or r["updated_at"] >= now - DONE_WINDOW_S]
                ev_counts = {r["id"]: len(ev_all.get(r["id"], [])) for r in recent_rows}
                fp = _fingerprint(recent_rows, ev_counts, only_you, f"{day}:{now // 3600}",
                                  [roles.get(key), sorted(placed & {r["id"] for r in recent_rows}), ids.get(key),
                                   meet_sig, sorted((r["id"], drafts[r["id"]]) for r in recent_rows if r["id"] in drafts),
                                   sorted((r["id"], spoke[r["id"]]) for r in recent_rows if r["id"] in spoke)])
                if not force and old.get(key) == fp:
                    out["unchanged"] += 1
                    continue
                done_7d = sum(1 for r in rows if r["status"] == "done" and r["updated_at"] >= now - DONE_WINDOW_S)
                b = build(key, recent_rows, now=now, evidence=ev_all, only_you=only_you, meetings=meetings,
                          people_ids=ids, done_7d=done_7d, third_party=placed, role=roles.get(key), drafts=drafts, spoke=spoke)
                if key == OWNER_KEY:
                    b["display_name"] = OWNER_DISPLAY
                con.execute(
                    "INSERT INTO person_brief (person_key, display_name, person_id, relationship, relationship_source,"
                    " stakes_score, next_touch_at, next_touch_kind, headline, why, jobs, only_you, owed, recent,"
                    " counts, card_ids, fingerprint, refreshed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(person_key) DO UPDATE SET display_name=excluded.display_name,"
                    " person_id=excluded.person_id, relationship=excluded.relationship,"
                    " relationship_source=excluded.relationship_source, stakes_score=excluded.stakes_score,"
                    " next_touch_at=excluded.next_touch_at, next_touch_kind=excluded.next_touch_kind,"
                    " headline=excluded.headline, why=excluded.why, jobs=excluded.jobs, only_you=excluded.only_you,"
                    " owed=excluded.owed, recent=excluded.recent, counts=excluded.counts, card_ids=excluded.card_ids,"
                    " fingerprint=excluded.fingerprint, refreshed_at=excluded.refreshed_at",
                    (key, b["display_name"], b["person_id"], b["relationship"], b["relationship_source"],
                     b["stakes_score"], b["next_touch_at"], b["next_touch_kind"], b["headline"], b["why"],
                     json.dumps(b["jobs"]), json.dumps(b["only_you"]), json.dumps(b["owed"]),
                     json.dumps(b["recent"]), json.dumps(b["counts"]), json.dumps(b["card_ids"]), fp, now))
                out["written"] += 1
            if want is None:
                for key in set(old) - live_keys:
                    con.execute("DELETE FROM person_brief WHERE person_key=?", (key,))
                    out["dropped"] += 1
    finally:
        con.close()
    return out


def _read(path: Optional[str] = None) -> Optional[sqlite3.Connection]:
    """A plain read connection for the HTTP paths: no schema script, no migration, no write lock."""
    p = path or ledger.db_path()
    if not os.path.exists(p):
        return None
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    con.row_factory = sqlite3.Row
    return con


def _canon(person_key: str, path: Optional[str] = None) -> str:
    """The canonical key, resolved against THIS register's aliases (not the default one)."""
    raw = ledger.raw_key(person_key)
    return persons.alias_map(path or ledger.db_path()).get(raw, raw)


def _brief_key(con, person_key: str, path: Optional[str] = None) -> str:
    """Whose brief a name opens: the spelling's own while rows still sit under it (put back by undo, the
    alias still live) and refresh still keeps a brief for it, else its person's (a just-merged spelling
    before the next refresh, or an undone row that has since closed)."""
    raw, canon = ledger.raw_key(person_key), _canon(person_key, path)
    if raw != canon and con.execute("SELECT 1 FROM person_brief WHERE person_key=? AND EXISTS"
                                    " (SELECT 1 FROM obligations WHERE person_key=?)", (raw, raw)).fetchone():
        return raw
    return canon


def get(person_key: str, path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    con = _read(path)
    if con is None:
        return None
    try:
        r = con.execute("SELECT * FROM person_brief WHERE person_key=?", (_brief_key(con, person_key, path),)).fetchone()
    except sqlite3.Error:   # no person_brief table yet, or the register is unreadable
        return None
    finally:
        con.close()
    if not r:
        return None
    b = dict(r)
    b.setdefault("card_ids", "[]")   # a register not yet migrated by refresh()
    for k in ("jobs", "only_you", "owed", "recent", "counts", "card_ids"):
        b[k] = json.loads(b[k])
    return b


def ranked(limit: int = 3, path: Optional[str] = None) -> List[Dict[str, Any]]:
    """People by stakes, for the chat answer and the tray (top N, one line each). Read-only."""
    con = _read(path)
    if con is None:
        return []
    try:
        keys = [r[0] for r in con.execute("SELECT person_key FROM person_brief ORDER BY stakes_score DESC,"
                                          " COALESCE(next_touch_at, 1 << 62) LIMIT ?", (limit * 2,))]
    except sqlite3.Error:
        return []
    finally:
        con.close()
    out, seen_keys = [], set()
    for b in (get(k, path) for k in keys):   # a key that just became an alias resolves to its person
        if b and b["person_key"] not in seen_keys:
            seen_keys.add(b["person_key"])
            out.append(b)
    return out[:limit]


def seen(person_key: str, path: Optional[str] = None, now: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """He opened this brief: stamp it. No refresh here (a tap must not scan the register or call the
    people API; the obligations cycle refreshes). An unknown key is answered from a read connection
    (None, nothing written, no write lock); only a known key takes a short write."""
    now = int(now if now is not None else time.time())
    con = _read(path)
    if con is None:
        return None
    try:
        key = _brief_key(con, person_key, path)
    except sqlite3.Error:
        return None
    finally:
        con.close()
    if get(key, path) is None:
        return None
    con = sqlite3.connect(path or ledger.db_path(), timeout=5)
    try:
        with con:
            con.execute("UPDATE person_brief SET last_seen_by_shaw_at=? WHERE person_key=?", (now, key))
    finally:
        con.close()
    return get(key, path)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Person briefs: refresh / show.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("refresh")
    r.add_argument("--force", action="store_true")
    r.add_argument("--classify", action="store_true", help="ask Jev the only-you question for unclassed rows")
    s = sub.add_parser("show")
    s.add_argument("person")
    t = sub.add_parser("top")
    t.add_argument("--n", type=int, default=3)
    args = ap.parse_args(argv)
    if args.cmd == "refresh":
        if args.classify:
            print(json.dumps(classify_only_you(persons.live_decide)))
        print(json.dumps(refresh(force=args.force)))
    elif args.cmd == "show":
        print(json.dumps(get(args.person), indent=1))
    elif args.cmd == "top":
        for b in ranked(args.n):
            print(f"{b['display_name']} ({b['relationship']}) · {b['headline']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
