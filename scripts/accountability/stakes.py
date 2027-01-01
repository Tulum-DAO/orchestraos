"""Stakes + due time for every live obligation: what the Now tray ranks (docs/SPEC_now-tray.md).

One `stakes` row per obligation, kept beside the register (a side table: the obligations table is
shared by intake, postcall, client_brief and friday's peer API, and is never rewritten here):
  * relationship (client > prospect > partner > team > vendor > personal > other) and where it came
    from: the people DB tag, else ONE model classification that is cached and never re-asked;
  * money at stake (amount + currency when known, a short note), and who is blocked (person|agent);
  * due_at (UTC epoch) + due_source + due_why: the spec's "When is it due?" rules, first that applies:
      named_date > shaw_promise > before_meeting > nudge > relationship_default; fyi = no due, no item;
  * top_today: the day's most important row (a date, in the owner's zone), set at the start of his
    day and kept until the row is done.
`direction` (promised|asked|owed) stays on the obligation; the feed carries it.

Privacy: the feed shows `what` / `offer` paraphrases and the why line only, never an excerpt.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

try:
    from . import ledger, wording
except ImportError:  # run as a script
    import ledger, wording  # type: ignore

RELATIONSHIPS = ("client", "prospect", "partner", "team", "vendor", "personal", "other")
# people DB tags seen 2026-12-31 -> the spec's tiers
_TAG_TIER = {
    "client": "client", "direct_client": "client", "client_contact": "client", "client_team": "client",
    "prospect": "prospect", "prospect_partner": "prospect",
    "partner": "partner", "business_partner": "partner", "connector": "partner",
    "active_collaborator": "partner",
    "team": "team", "vendor": "vendor", "vendor_contact": "vendor",
    "family": "personal", "friend": "personal", "personal": "personal",
}
DUE_SOURCES = ("named_date", "shaw_promise", "before_meeting", "nudge", "relationship_default", "none")
# Expected reply time when nothing else names one (spec rule 5), in hours; client = same business day.
DEFAULT_REPLY_H = {"prospect": 24, "partner": 48, "team": 48, "vendor": 72, "personal": 72, "other": 72}
PREP_S = 2 * 3600            # due before a meeting = start minus prep time
MEETING_HORIZON_S = 14 * 86400
END_OF_DAY_H = 18            # a bare date is due at the end of his working day
DAY_START_H = 6
# Overdue urgency decays with age (gm GO msg_5902a39a, the single ageing rule for person rows): a
# commitment a day late outranks one two weeks late. A row whose due is long gone moves to ONE "Old
# backlog" tray item for triage (gm msg_91fd7f84): an inferred due 7 days gone, a named or promised
# date 14 days gone. A fresh signal brings it back with a recomputed due.
STALE_INFERRED_S = 7 * 86400
STALE_DATED_S = 14 * 86400

_SCHEMA = """
CREATE TABLE IF NOT EXISTS stakes (
  obligation_id       TEXT PRIMARY KEY,
  relationship        TEXT,
  relationship_source TEXT,
  money_amount        REAL,
  money_currency      TEXT,
  money_note          TEXT,
  money_kind          TEXT,
  blocked             TEXT NOT NULL DEFAULT 'none' CHECK (blocked IN ('none','person','agent')),
  blocked_note        TEXT,
  fyi                 INTEGER NOT NULL DEFAULT 0,
  nudge               INTEGER NOT NULL DEFAULT 0,
  due_at              INTEGER,
  due_source          TEXT NOT NULL DEFAULT 'none',
  due_why             TEXT,
  top_today           TEXT,
  extracted_at        INTEGER,
  cleared_as          TEXT,
  updated_at          INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS relationship_cache (
  person_key   TEXT PRIMARY KEY,
  relationship TEXT NOT NULL,
  source       TEXT NOT NULL,
  at           INTEGER NOT NULL
);
"""


def connect(path: Optional[str] = None):
    con = ledger.connect(path)
    con.executescript(_SCHEMA)
    have = {r[1] for r in con.execute("PRAGMA table_info(stakes)")}
    for col in ("extracted_at INTEGER", "cleared_as TEXT", "money_kind TEXT"):
        if col.split()[0] not in have:
            ledger._add_column(con, "stakes", *col.split())
    if "priority" not in have:   # a human ranking; < 0 = parked by the owner (briefs adds it too)
        ledger._add_column(con, "stakes", "priority", "INTEGER NOT NULL DEFAULT 0")
    return con


def tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("OWNER_TZ") or ledger_tz())


def ledger_tz() -> str:
    try:
        with open(os.path.expanduser("~/.orchestra/state/shaw-location.json")) as f:
            return json.load(f).get("tz") or "America/New_York"
    except (OSError, ValueError):
        return "America/New_York"


# --- relationship -----------------------------------------------------------------------------

def tier(tag: Optional[str]) -> Optional[str]:
    """A people DB tag -> the spec's tier; 'contact' / empty = untagged (None)."""
    t = (tag or "").strip().lower()
    if not t or t == "contact":
        return None
    return _TAG_TIER.get(t, t if t in RELATIONSHIPS else None)


def relationship_for(person: str, kind: str, people: Iterable[Dict[str, Any]], *, con=None,
                     classify: Optional[Callable[[str], Optional[str]]] = None,
                     now: Optional[int] = None) -> Dict[str, str]:
    """{relationship, source}. people DB tag first (name or alias match), then the cache, then ONE
    model call (`classify`) whose answer is cached; a personal row with nothing better = personal."""
    key = ledger.person_key(person)
    for p in people:
        names = [p.get("name") or ""] + list(p.get("aliases") or [])
        if any(ledger.person_key(n) == key for n in names if n):
            t = tier(p.get("relationship"))
            if t:
                return {"relationship": t, "source": "people_db"}
            break
    if con is not None:
        hit = con.execute("SELECT relationship, source FROM relationship_cache WHERE person_key=?",
                          (key,)).fetchone()
        # a cached "other" only means "asked once, no answer": it never hides a personal row
        if hit and (hit[0] != "other" or kind != "personal"):
            return {"relationship": hit[0], "source": hit[1]}
    if kind == "personal":
        return {"relationship": "personal", "source": "kind"}
    if classify is not None and person and person != ledger.UNKNOWN_PERSON:
        got = classify(person)
        if got in RELATIONSHIPS:
            if con is not None:
                with con:
                    con.execute("INSERT OR REPLACE INTO relationship_cache VALUES (?,?,?,?)",
                                (key, got, "model", int(now or time.time())))
            return {"relationship": got, "source": "model"}
    return {"relationship": "other", "source": "default"}


# --- calendar ---------------------------------------------------------------------------------

def _unfold(text: str) -> List[str]:
    out: List[str] = []
    for line in text.splitlines():
        if line[:1] in (" ", "\t") and out:
            out[-1] += line[1:]
        else:
            out.append(line)
    return out


def _ics_time(prop: str, value: str) -> Optional[int]:
    m = re.match(r"(\d{8})(T(\d{6})(Z)?)?$", value.strip())
    if not m:
        return None
    if not m.group(2):
        d = datetime.strptime(m.group(1), "%Y%m%d").replace(tzinfo=tz())
        return int(d.timestamp())
    d = datetime.strptime(m.group(1) + m.group(3), "%Y%m%d%H%M%S")
    if m.group(4):
        return int(d.replace(tzinfo=ZoneInfo("UTC")).timestamp())
    tzid = re.search(r"TZID=([^;:]+)", prop)
    try:
        zone = ZoneInfo(tzid.group(1)) if tzid else tz()
    except Exception:
        zone = tz()
    return int(d.replace(tzinfo=zone).timestamp())


def meetings(ics_text: str, *, now: int, horizon_s: int = MEETING_HORIZON_S) -> List[Dict[str, Any]]:
    """Upcoming single events (start in [now, now+horizon]) with summary + attendee names/emails.
    Recurring series are skipped: a prep deadline comes from a one-off meeting with someone."""
    evs, cur = [], None
    for line in _unfold(ics_text):
        if line == "BEGIN:VEVENT":
            cur = {"summary": "", "people": [], "start": None, "rrule": False}
        elif line == "END:VEVENT" and cur is not None:
            if cur["start"] and not cur["rrule"] and now <= cur["start"] <= now + horizon_s:
                evs.append(cur)
            cur = None
        elif cur is not None and ":" in line:
            prop, _, val = line.partition(":")
            name = prop.split(";", 1)[0].upper()
            if name == "DTSTART":
                cur["start"] = _ics_time(prop, val)
            elif name == "SUMMARY":
                cur["summary"] = val.replace("\\,", ",")
            elif name == "RRULE":
                cur["rrule"] = True
            elif name == "ATTENDEE":
                cn = re.search(r'CN="?([^;:"]+)', prop)
                cur["people"].append((cn.group(1) if cn else "") + " " + val.replace("mailto:", ""))
    return sorted(evs, key=lambda e: e["start"])


def next_meeting_with(person: str, evs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """First upcoming meeting naming this person (attendee name/email or the title)."""
    toks = [t for t in re.findall(r"[a-z]+", (person or "").lower()) if len(t) > 2]
    if not toks or person == ledger.UNKNOWN_PERSON:
        return None
    full = " ".join(toks)
    for e in evs:
        hay = (e["summary"] + " " + " ".join(e["people"])).lower()
        # a full name must appear whole; a single first name must match a word
        if len(toks) > 1 and full in re.sub(r"[^a-z]+", " ", hay):
            return e
        if len(toks) == 1 and re.search(rf"\b{re.escape(toks[0])}\b", hay):
            return e
    return None


# --- due inference ----------------------------------------------------------------------------

def _end_of(date_str: str) -> Optional[int]:
    try:
        d = datetime.strptime(str(date_str)[:10], "%Y-%m-%d")
    except ValueError:
        return None
    if len(str(date_str)) > 10:
        try:
            dt = datetime.fromisoformat(str(date_str))
            return int((dt if dt.tzinfo else dt.replace(tzinfo=tz())).timestamp())
        except ValueError:
            pass
    return int(d.replace(hour=END_OF_DAY_H, tzinfo=tz()).timestamp())


def _client_default(seen: int) -> int:
    """Same business day; a message after 15:00 (or on a weekend) = next business morning 10:00."""
    d = datetime.fromtimestamp(seen, tz())
    if d.weekday() < 5 and d.hour < 15:
        return int(d.replace(hour=END_OF_DAY_H, minute=0, second=0).timestamp())
    n = d + timedelta(days=1)
    while n.weekday() >= 5:
        n += timedelta(days=1)
    return int(n.replace(hour=10, minute=0, second=0).timestamp())


def _hm(ts: int) -> str:
    d = datetime.fromtimestamp(ts, tz())
    return d.strftime("%-I:%M %p").replace(":00 ", " ").lower()


def _when_label(ts: int, now: int) -> str:
    d, n = datetime.fromtimestamp(ts, tz()), datetime.fromtimestamp(now, tz())
    if ts < now:
        return "overdue"
    if d.date() == n.date():
        return f"due {_hm(ts)}"
    if d.date() == (n + timedelta(days=1)).date():
        return f"due tomorrow {_hm(ts)}"
    return f"due {d.strftime('%a')} {_hm(ts)}"


def infer_due(row: Dict[str, Any], *, relationship: str, seen: int, now: int,
              meeting: Optional[Dict[str, Any]] = None, nudge: bool = False, fyi: bool = False,
              by_when_source: Optional[str] = None,
              reply_hours: Optional[float] = None) -> Dict[str, Any]:
    """{due_at, due_source, due_why} by the spec's first-rule-that-applies order.
    `row.by_when` is a date the message named, or the owner's own promise when direction=promised
    (by_when_source overrides: 'named_date' | 'shaw_promise'). `seen` = when the ask was last seen.
    `reply_hours` = his own typical reply time to this person (history), which adjusts rule 5."""
    if fyi:
        return {"due_at": None, "due_source": "none", "due_why": "FYI, not an obligation"}
    rel = relationship or "other"
    bits = [rel]
    promised = row.get("direction") == "promised"
    if row.get("by_when"):
        at = _end_of(row["by_when"])
        # A date long gone (backlog) yields to a FRESH signal: a message after it, a nudge or a
        # coming meeting re-enters the row with a recomputed due, never the old one (gm msg_91fd7f84).
        if at is not None and at < now - STALE_DATED_S and (seen > at or nudge or meeting):
            at = None
        if at is not None:
            src = by_when_source or ("shaw_promise" if promised else "named_date")
            bits += [_when_label(at, now), "you promised" if src == "shaw_promise" else "they named the date"]
            return {"due_at": at, "due_source": src, "due_why": " · ".join(bits)}
    if meeting and meeting.get("start"):
        at = meeting["start"] - PREP_S
        bits += [_when_label(at, now), f"before your {_hm(meeting['start'])} meeting"]
        return {"due_at": at, "due_source": "before_meeting", "due_why": " · ".join(bits)}
    if nudge:
        bits += ["due now", "they followed up"]
        return {"due_at": min(now, seen), "due_source": "nudge", "due_why": " · ".join(bits)}
    if rel == "client":
        at = _client_default(seen)
    else:
        at = seen + int(DEFAULT_REPLY_H.get(rel, 72) * 3600)
    if reply_hours is not None and reply_hours > 0:
        # his own habit with this person pulls the default toward it, never past 2x either way
        base = at - seen
        at = seen + int(min(max(reply_hours * 3600, base / 2), base * 2))
        bits += [_when_label(at, now), "your usual reply time"]
    else:
        bits += [_when_label(at, now), f"usual for a {rel}"]
    if promised:
        bits.append("you promised")
    return {"due_at": at, "due_source": "relationship_default", "due_why": " · ".join(bits)}


# --- store + feed -----------------------------------------------------------------------------

_COLS = ("relationship", "relationship_source", "money_amount", "money_currency", "money_note",
         "blocked", "blocked_note", "fyi", "nudge", "due_at", "due_source", "due_why", "top_today",
         "extracted_at", "cleared_as", "money_kind")


def put(oid: str, path: Optional[str] = None, now: Optional[int] = None, **vals) -> None:
    bad = set(vals) - set(_COLS)
    if bad:
        raise ValueError(f"unknown stakes fields {sorted(bad)}")
    if "due_source" in vals and vals["due_source"] not in DUE_SOURCES:
        raise ValueError(f"due_source must be one of {DUE_SOURCES}")
    now = int(now if now is not None else time.time())
    con = connect(path)
    try:
        with con:
            con.execute("INSERT OR IGNORE INTO stakes (obligation_id, updated_at) VALUES (?,?)", (oid, now))
            if vals:
                sets = ", ".join(f"{k}=?" for k in vals)
                con.execute(f"UPDATE stakes SET {sets}, updated_at=? WHERE obligation_id=?",
                            (*vals.values(), now, oid))
    finally:
        con.close()


def get(oid: str, path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    con = connect(path)
    try:
        r = con.execute("SELECT * FROM stakes WHERE obligation_id=?", (oid,)).fetchone()
        return dict(r) if r else None
    finally:
        con.close()


def _today(now: int) -> str:
    return datetime.fromtimestamp(now, tz()).strftime("%Y-%m-%d")


MONEY_KINDS = ("revenue", "cost", "price_mention")
# Until stakes_extract has asked Jev for money_kind on a row, its note/title stands in for "revenue":
# words for money owed to him, unless the same text reads as money he pays out.
_REVENUE_HINT = re.compile(r"\binvoices?\b|\bretainers?\b|\bcommissions?\b|\bfees?\b|\bowe[sd]?\b", re.I)
_COST_HINT = re.compile(r"\bpay(?:ing)? (?:the|for|my|our|a|an|his|her)\b|\bpaid\b|\bvendor\b|\bbill\b|\brent\b", re.I)


def money_weight(item: Dict[str, Any]) -> int:
    """Money counts only when it is the owner's revenue, scaled by amount (gm GO msg_5902a39a). A price,
    budget or threshold mentioned in passing, or a cost, weighs nothing."""
    kind = item.get("money_kind")
    text = f"{item.get('money_note') or ''} {item.get('what') or ''}"
    if kind is None and _REVENUE_HINT.search(text) and not _COST_HINT.search(text):
        kind = "revenue" if (item.get("money_amount") or item.get("money_note")) else None
    if kind != "revenue":
        return 0
    amt = item.get("money_amount")
    if not amt:
        return 1          # revenue with no amount written: a weaker signal than any known sum
    return 3 if amt < 1000 else 5 if amt < 10000 else 6


def urgency(item: Dict[str, Any], now: int) -> int:
    """5 due within 2 h or under a day late, then decaying with lateness: 4 (< 3 d), 3 (< 7 d), 2 (older).
    A due we inferred ourselves (relationship_default) is a guess, not a commitment: capped at 3."""
    due = item.get("due_at")
    hours = (due - now) / 3600 if due else 999
    if hours < 0:
        u = 5 if hours > -24 else 4 if hours > -72 else 3 if hours > -168 else 2
    else:
        u = 5 if hours < 2 else 3 if hours < 12 else 2 if hours < 36 else 1
    return min(u, 3) if item.get("due_source") == "relationship_default" else u


def _rank_key(item: Dict[str, Any], now: int):
    """A provisional order for picking the day's top row, and the person row's stakes x urgency. Max
    weight 15 x urgency 5 = 75; the tray maps it onto its card scale (builder, gm msg_5902a39a) and adds
    no second urgency. The stale cut (briefs: a third; the Old backlog lane) is a lane rule, not ageing."""
    rel_w = {"client": 6, "prospect": 5, "partner": 4, "team": 3, "vendor": 2, "personal": 2, "other": 1}
    stakes_w = rel_w.get(item.get("relationship") or "other", 1)
    stakes_w += 2 if item.get("direction") in ("promised", "asked") else 0   # his move either way
    stakes_w += money_weight(item)
    stakes_w += 1 if item.get("blocked") not in (None, "none") else 0
    due = item.get("due_at")
    return (-(stakes_w * urgency(item, now)), due or 1 << 62)


FEED_STATUSES = ("open", "offered", "declined", "handed", "delivered", "reply_offered")
# The owner's move vs an agent's: a handed row is "in motion" (the agent's line), never a due item;
# a declined row ("Not now") stays on his list but is not pushed at him.
YOURS_STATUSES = ("open", "offered", "delivered", "reply_offered")


def is_stale(item: Dict[str, Any], now: int) -> bool:
    due = item.get("due_at")
    if due is None:
        return False
    limit = STALE_INFERRED_S if item.get("due_source") in ("relationship_default", "nudge") else STALE_DATED_S
    return due < now - limit


def tray_feed(now: Optional[int] = None, path: Optional[str] = None, *,
              horizon: str = "today") -> List[Dict[str, Any]]:
    """Live obligations for the Now tray: the day's top row + the owner's own rows due by end of his
    day, not stale ('today'), or every live row ('all', with lane + stale). FYI rows never appear.
    lane: yours (his move) | agent (handed: in motion) | parked (declined). No excerpts."""
    now = int(now if now is not None else time.time())
    eod = int(datetime.fromtimestamp(now, tz()).replace(hour=23, minute=59, second=59).timestamp())
    today = _today(now)
    con = connect(path)
    try:
        q = ("SELECT o.id, o.person, o.what, o.direction, o.kind, o.by_when, o.owning_agent, o.offer,"
             " o.status, o.card_id, o.result_card_id, o.created_at, s.relationship, s.relationship_source,"
             " s.money_amount, s.money_currency, s.money_note, s.money_kind, s.blocked, s.blocked_note, s.due_at,"
             " s.due_source, s.due_why, s.top_today, COALESCE(s.fyi,0) AS fyi, COALESCE(s.priority,0) AS priority,"
             " (SELECT MIN(e.ts) FROM evidence e WHERE e.obligation_id=o.id) AS first_seen"
             " FROM obligations o LEFT JOIN stakes s ON s.obligation_id=o.id"
             f" WHERE o.status IN ({','.join('?' * len(FEED_STATUSES))})")
        rows = [dict(r) for r in con.execute(q, FEED_STATUSES)]
    finally:
        con.close()
    out = []
    for r in rows:
        if r["fyi"]:
            continue
        r["top_today"] = r["top_today"] == today
        r["lane"] = "yours" if r["status"] in YOURS_STATUSES else "agent" if r["status"] == "handed" else "parked"
        if r["priority"] < 0:
            r["lane"] = "parked"            # the owner parked it (not now): kept, never pushed at him
        r["stale"] = is_stale(r, now)
        due_today = (r["lane"] == "yours" and not r["stale"] and r["due_at"] is not None
                     and r["due_at"] <= eod)
        if horizon == "all" or r["top_today"] or due_today:
            r["fyi"] = bool(r["fyi"])
            out.append(r)
    out.sort(key=lambda it: (not it["top_today"],) + _rank_key(it, now))
    return out


TOP_N = 3   # "the day's most important" is plural (gm msg_1b7e9519): up to 3


def pick_top_today(now: Optional[int] = None, path: Optional[str] = None) -> List[str]:
    """At the start of his day flag the top few (up to TOP_N) live rows by the stakes fields; each
    stays flagged until done (a done row leaves the feed) and a fresh pick happens the next morning.
    Picks once a day: a later call that day returns the same ids, never refills a done slot."""
    now = int(now if now is not None else time.time())
    today = _today(now)
    con = connect(path)
    try:
        picked = [r[0] for r in con.execute(
            "SELECT obligation_id FROM stakes WHERE top_today=? ORDER BY updated_at, obligation_id", (today,))]
    finally:
        con.close()
    if picked:
        rows = {r["id"]: r for r in tray_feed(now, path, horizon="all")}
        return sorted((oid for oid in picked if oid in rows), key=lambda oid: _rank_key(rows[oid], now))
    live = [r for r in tray_feed(now, path, horizon="all")
            if r["status"] in ("open", "offered") and not r["stale"] and r["lane"] != "parked"]
    live.sort(key=lambda it: _rank_key(it, now))
    ids = [r["id"] for r in live[:TOP_N]]
    for oid in ids:
        put(oid, path, now, top_today=today)
    return ids


# --- refresh: compute relationship + due for every live row ---------------------------------

def _people_live() -> List[Dict[str, Any]]:
    import urllib.request
    try:
        with urllib.request.urlopen("http://localhost:8888/api/people", timeout=10) as r:
            d = json.load(r)
        return d.get("people", d) if isinstance(d, dict) else d
    except Exception:
        return []


def _ics_live() -> str:
    try:
        with open(os.path.expanduser("~/.orchestra/state/calendar/shaw.ics"), encoding="utf-8",
                  errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def refresh(now: Optional[int] = None, path: Optional[str] = None, *,
            people: Optional[List[Dict[str, Any]]] = None, ics_text: Optional[str] = None,
            classify: Optional[Callable[[str], Optional[str]]] = None,
            reply_hours_for: Optional[Callable[[List[str]], Optional[float]]] = None) -> Dict[str, int]:
    """Relationship + due for every live row (rules only; money/blocked/fyi/nudge are written by
    the extraction pass and kept). `reply_hours_for(source_refs)` = the owner's typical reply time
    in that conversation (message side supplies it from its store). Returns counts by due_source."""
    now = int(now if now is not None else time.time())
    people = _people_live() if people is None else people
    evs = meetings(_ics_live() if ics_text is None else ics_text, now=now)
    con = connect(path)
    counts: Dict[str, int] = {}
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT o.*, (SELECT MAX(COALESCE(ts, added_at)) FROM evidence e WHERE e.obligation_id=o.id)"
            " AS seen FROM obligations o"
            f" WHERE o.status IN ({','.join('?' * len(FEED_STATUSES))})", FEED_STATUSES)]
        for r in rows:
            s = con.execute("SELECT * FROM stakes WHERE obligation_id=?", (r["id"],)).fetchone()
            s = dict(s) if s else {}
            if s.get("relationship_source") == "owner":      # his own correction is final
                rel = {"relationship": s["relationship"], "source": "owner"}
            else:   # people DB tag > cached guess > kind; a newer tag always wins
                rel = relationship_for(r["person"], r["kind"], people, con=con, classify=classify, now=now)
            hours = None
            if reply_hours_for is not None:
                refs = [x for (x,) in con.execute("SELECT source_ref FROM evidence WHERE obligation_id=?",
                                                  (r["id"],))]
                hours = reply_hours_for(refs)
            d = infer_due(r, relationship=rel["relationship"], seen=int(r["seen"] or r["created_at"]),
                          now=now, meeting=next_meeting_with(r["person"], evs),
                          nudge=bool(s.get("nudge")), fyi=bool(s.get("fyi")), reply_hours=hours)
            with con:
                con.execute("INSERT OR IGNORE INTO stakes (obligation_id, updated_at) VALUES (?,?)",
                            (r["id"], now))
                con.execute("UPDATE stakes SET relationship=?, relationship_source=?, due_at=?,"
                            " due_source=?, due_why=?, updated_at=? WHERE obligation_id=?",
                            (rel["relationship"], rel["source"], d["due_at"], d["due_source"],
                             d["due_why"], now, r["id"]))
            counts[d["due_source"]] = counts.get(d["due_source"], 0) + 1
    finally:
        con.close()
    return counts


# --- Now tray CONTRACT v1.1 (orchestraos-builder msg_e535fcea): the obligation fields, its names --

_CONTRACT_DUE = {"named_date": "named", "shaw_promise": "promised", "before_meeting": "before_meeting",
                 "nudge": "nudge", "relationship_default": "expected_reply", "none": None, None: None}


def _iso(ts_: Optional[int]) -> Optional[str]:
    if ts_ is None:
        return None
    return datetime.fromtimestamp(int(ts_), ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")


def _person_ids(people: List[Dict[str, Any]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for p in people:
        if p.get("merged_into") or not p.get("id"):
            continue
        for n in [p.get("name") or ""] + list(p.get("aliases") or []):
            if n:
                out.setdefault(ledger.person_key(n), str(p["id"]))
    return out


def _contract_item(r: Dict[str, Any], ids: Dict[str, str], now: int) -> Dict[str, Any]:
    blocked = None
    if r.get("blocked") not in (None, "none"):
        blocked = {"who": r["blocked"], "note": r.get("blocked_note") or ""}
    offer = None
    if r.get("offer") and r.get("owning_agent") and r["status"] in ("open", "offered"):
        offer = {"agent": r["owning_agent"], "label": r["offer"]}
    return {
        "id": r["id"],
        # pinned against the first sighting, as briefs._worded does, so the tray and the brief agree
        "title": wording.second_person(wording.absolutize(
            r["what"], r.get("first_seen") or r.get("created_at"), tz().key)[0]),
        "person_id": ids.get(ledger.person_key(r["person"] or "")),
        "person_name": r["person"],
        "company_id": None,
        "relationship": r.get("relationship"),
        "money_amount": r.get("money_amount"),
        "money_currency": r.get("money_currency"),
        "promised_by": "shaw" if r["direction"] == "promised" else "them",
        "due_at": _iso(r.get("due_at")),
        "due_source": _CONTRACT_DUE.get(r.get("due_source")),
        "agent_offer": offer,
        "status": "open",
        "created_at": _iso(r.get("created_at")),
        "top_today": _today(now) if r["top_today"] else None,
        "blocked": blocked,
        "fyi": False,
        "why_hint": r.get("due_why"),
        "register_status": r["status"],
        "card_id": r.get("result_card_id") or r.get("card_id"),
    }


def _backlog_rows(now: int, path: Optional[str]) -> List[Dict[str, Any]]:
    return [r for r in tray_feed(now, path, horizon="all")
            if r["lane"] == "yours" and r["stale"] and not r["top_today"]]


def _backlog_order(r: Dict[str, Any]):
    """Money first, then his promises, then oldest due."""
    return (0 if r.get("money_amount") or r.get("money_note") else 1,
            0 if r["direction"] == "promised" else 1, r.get("due_at") or 0)


def contract_feed(now: Optional[int] = None, path: Optional[str] = None, *,
                  people: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Obligations in the contract's field names: the owner's own live rows that are not stale, the
    day's top rows, and ONE "Old backlog (N)" item standing for every stale row (gm msg_91fd7f84:
    overdue never fades; the backlog is triaged, not dropped). Handed rows are the builder's
    in_motion items; declined ("Not now") and FYI rows are left out. Extra keys are additive."""
    now = int(now if now is not None else time.time())
    ids = _person_ids(_people_live() if people is None else people)
    out, n_backlog = [], 0
    for r in tray_feed(now, path, horizon="all"):
        if r["top_today"] or (r["lane"] == "yours" and not r["stale"]):
            out.append(_contract_item(r, ids, now))
        elif r["lane"] == "yours" and r["stale"]:
            n_backlog += 1
    if n_backlog:
        out.append({
            "id": "backlog", "backlog": True, "count": n_backlog,
            "title": f"Old backlog ({n_backlog})",
            "why_hint": "overdue for a while · done, snooze or dismiss (not yours)",
            "person_id": None, "person_name": None, "company_id": None, "relationship": None,
            "money_amount": None, "money_currency": None, "promised_by": None, "due_at": None,
            "due_source": None, "agent_offer": None, "status": "open", "created_at": None,
            "top_today": None, "blocked": None, "fyi": False, "register_status": "backlog", "card_id": None,
        })
    return out


def backlog_list(now: Optional[int] = None, path: Optional[str] = None, *,
                 people: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """The triage list behind the "Old backlog" item: grouped by person, money / promised / oldest
    first inside a group, groups ordered by their first row. Each row carries the contract fields."""
    now = int(now if now is not None else time.time())
    ids = _person_ids(_people_live() if people is None else people)
    groups: Dict[str, Dict[str, Any]] = {}
    for r in sorted(_backlog_rows(now, path), key=_backlog_order):
        key = ledger.person_key(r["person"] or "")
        g = groups.setdefault(key, {"person_name": r["person"], "person_id": ids.get(key), "items": []})
        g["items"].append(_contract_item(r, ids, now))
    return list(groups.values())


def backlog_feed(now: Optional[int] = None, path: Optional[str] = None, *,
                 people: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Contract v1.2: exactly the stale rows contract_feed folds into "Old backlog (N)", flat, in the
    contract's fields plus stale_reason (inferred_due_7d | named_due_14d); money, then his promises,
    then oldest due first. Handed, declined and FYI rows stay out (same as contract_feed)."""
    now = int(now if now is not None else time.time())
    ids = _person_ids(_people_live() if people is None else people)
    out = []
    for r in sorted(_backlog_rows(now, path), key=_backlog_order):
        it = _contract_item(r, ids, now)
        it["stale_reason"] = ("inferred_due_7d" if r.get("due_source") in ("relationship_default", "nudge")
                              else "named_due_14d")
        out.append(it)
    return out


# Row actions = the contract's act verbs (v1.2, agreed with orchestraos-builder): done | dismiss | snooze.
# done writes the register done; dismiss with a reason that says the row is not his writes the
# register dropped (recorded as such, nothing deleted); any other dismiss and every snooze live in
# the builder's act store only (hidden on every device, the register row stays open and comes back).
DROP_REASONS = ("not_mine", "dropped")


def tray_done(oid: str, path: Optional[str] = None) -> bool:
    """The tray's "done" act writes back here so the register and the act store never disagree.
    True when the row was live and is now done; a row already finished is left as it is."""
    row = ledger.get(oid, path)
    if row is None or row["status"] not in FEED_STATUSES:
        return False
    ledger.mark_done(oid, path)
    put(oid, path, cleared_as="done")
    return True


def tray_dismiss(oid: str, reason: Optional[str] = None, path: Optional[str] = None) -> bool:
    """The tray's "dismiss" act with its reason. not_mine / dropped -> register dropped, recorded in
    stakes.cleared_as as "dismiss:<reason>". Any other reason changes nothing here (False)."""
    if reason not in DROP_REASONS:
        return False
    row = ledger.get(oid, path)
    if row is None or row["status"] not in FEED_STATUSES:
        return False
    ledger.mark_dropped(oid, path)
    put(oid, path, cleared_as=f"dismiss:{reason}")
    return True


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Now tray obligations feed (JSON).")
    ap.add_argument("cmd", choices=["feed", "contract", "backlog", "top", "refresh", "done", "dismiss"])
    ap.add_argument("--reason", choices=DROP_REASONS)
    ap.add_argument("obligation_id", nargs="?")
    ap.add_argument("--all", action="store_true", help="every live row, not just today's")
    a = ap.parse_args(argv)
    if a.cmd == "contract":
        print(json.dumps({"obligations": contract_feed()}, indent=1))
    elif a.cmd == "backlog":
        print(json.dumps({"items": backlog_feed(), "groups": backlog_list()}, indent=1))
    elif a.cmd in ("done", "dismiss"):
        if not a.obligation_id:
            ap.error(f"{a.cmd} needs an obligation id")
        ok = tray_done(a.obligation_id) if a.cmd == "done" else tray_dismiss(a.obligation_id, a.reason)
        print(json.dumps({"ok": ok, "id": a.obligation_id}))
    elif a.cmd == "refresh":
        print(json.dumps(refresh()))
    elif a.cmd == "top":
        print(json.dumps({"top_today": pick_top_today()}))
    else:
        print(json.dumps({"items": tray_feed(horizon="all" if a.all else "today")}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
