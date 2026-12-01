"""Commitment ledger: ONE register of the owner's obligations across calls, messages and email.

The owner's ask: keep track of every obligation they say they will do, or are asked to do. One
row per obligation (person, what, by when, promised|asked, owning agent, evidence from every
source). The open list IS the tracking: the morning briefing and "give me my update" read
`open_obligations()`.

Directions: promised (the owner said they would), asked (someone asked the owner), owed (someone
owes the owner: tracked and reminded when overdue, never offered to an agent). An owed row never
merges with the owner's own promised/asked rows.

Cards (gm contract v2; NO quota anywhere):
  * a row gets a card only when an agent can really act on it (`offer` is set);
  * one card per obligation, ever: a second source attaches its evidence to the existing row;
  * quiet hours (22:00-07:30 local) hold a card until morning, they never cap anything.

Lifecycle: open -> offered -> handed -> delivered -> done; declined / dropped are terminal for
cards (a declined row stays on the list). offered = card asks "want <agent> to <work>?";
handed = the owner said yes and the owning agent has the task; delivered = the result card
(finished work, plus a reply to the sender when a message spawned it) is with the owner.
Nothing here acts as the owner.

Privacy: `what` / `offer` are short paraphrases any reader may show. `evidence.excerpt` holds the
real message or transcript text for the owner's own card ONLY; other readers never quote it.
The file is 0600 in a 0700 directory. Paths are read from the environment at call time.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

DEFAULT_DB = "~/.orchestra/state/accountability/obligations.db"
QUIET_START_MIN = 22 * 60
QUIET_END_MIN = 7 * 60 + 30
OPEN_STATUSES = ("open", "offered", "declined", "handed", "delivered")
MATCHABLE_STATUSES = ("open", "offered", "declined", "handed")  # a delivered row is finished work
MATCH_RATIO = 0.72      # difflib ratio on normalised `what`
MATCH_JACCARD = 0.5     # content-token overlap on `what`
DIRECTIONS = ("promised", "asked", "owed")
REMINDABLE_STATUSES = OPEN_STATUSES   # a delivered draft awaiting review is still open work
# A promised deliverable leads the filing order (the owner's example: API docs promised on a call).
DELIVERABLE_VERBS = {"draft", "send", "write", "review", "share", "deliver", "finish", "email"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS obligations (
  id            TEXT PRIMARY KEY,
  person        TEXT NOT NULL,
  person_key    TEXT NOT NULL,
  what          TEXT NOT NULL,
  direction     TEXT NOT NULL CHECK (direction IN ('promised','asked','owed')),
  by_when       TEXT,
  owning_agent  TEXT,
  offer         TEXT,
  status        TEXT NOT NULL DEFAULT 'open',
  card_id       TEXT,
  result_card_id TEXT,
  result_ref    TEXT,
  reminded_at   INTEGER,
  reminder_claim TEXT,
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS obligations_person ON obligations(person_key, status);
CREATE TABLE IF NOT EXISTS evidence (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  obligation_id TEXT NOT NULL REFERENCES obligations(id),
  source        TEXT NOT NULL,
  source_ref    TEXT NOT NULL UNIQUE,
  sender        TEXT,
  label         TEXT,
  ts            INTEGER,
  excerpt       TEXT,
  added_at      INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS attach_log (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  obligation_id TEXT NOT NULL,
  source        TEXT NOT NULL,
  source_ref    TEXT NOT NULL,
  method        TEXT NOT NULL,
  score         REAL,
  at            INTEGER NOT NULL
);
"""

_STOP = {"the", "a", "an", "to", "of", "for", "on", "in", "and", "or", "with", "about", "my",
         "your", "his", "her", "their", "our", "it", "this", "that", "some", "any", "by", "up",
         "draft", "send", "do", "make", "get", "work", "update"}


def db_path() -> str:
    return os.path.expanduser(os.environ.get("ACCOUNTABILITY_DB") or DEFAULT_DB)


def connect(path: Optional[str] = None) -> sqlite3.Connection:
    path = path or db_path()
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    fresh = not os.path.exists(path)
    if fresh:
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    os.chmod(path, 0o600)
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(_SCHEMA)
    _migrate(con)
    return con


def _migrate(con: sqlite3.Connection) -> None:
    """A register made before `owed` / `reminded_at` is rebuilt in place (SQLite cannot widen a
    CHECK), keeping every row and column it already had."""
    sql = con.execute("SELECT sql FROM sqlite_master WHERE name='obligations'").fetchone()[0]
    if "'owed'" in sql and "reminder_claim" in sql:
        return
    con.execute("BEGIN IMMEDIATE")
    try:
        sql = con.execute("SELECT sql FROM sqlite_master WHERE name='obligations'").fetchone()[0]
        if "'owed'" in sql and "reminder_claim" in sql:
            con.rollback()
            return
        cols = [r[1] for r in con.execute("PRAGMA table_info(obligations)")]
        table = _SCHEMA[:_SCHEMA.index(");") + 2].replace("IF NOT EXISTS obligations", "obligations_new")
        con.execute(table)
        names = ", ".join(cols)
        con.execute(f"INSERT INTO obligations_new ({names}) SELECT {names} FROM obligations")
        con.execute("DROP TABLE obligations")
        con.execute("ALTER TABLE obligations_new RENAME TO obligations")
        con.execute("CREATE INDEX IF NOT EXISTS obligations_person ON obligations(person_key, status)")
        con.commit()
    except Exception:
        con.rollback()
        raise


# --------------------------------------------------------------------------- matching

def person_key(name: str) -> str:
    s = (name or "").strip().lower()
    digits = re.sub(r"\D", "", s)
    if digits and len(digits) >= 7 and not re.search(r"[a-z]", s):
        return digits[-10:]  # a phone number: compare the national part
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", s)).strip()


def _same_person(a: str, b: str) -> bool:
    # Exact name only: a bare "Chris" never joins "Chris Lee" by itself (a writer that knows they
    # are the same person passes match_id).
    return bool(a) and a == b


def _same_side(a: str, b: str) -> bool:
    """owed (someone owes the owner) never joins the owner's own promised/asked rows."""
    return (a == "owed") == (b == "owed")


def _norm_what(what: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (what or "").lower())).strip()


def _tokens(what: str) -> set:
    toks = set()
    for t in _norm_what(what).split():
        if t in _STOP:
            continue
        toks.add(t[:-1] if len(t) > 3 and t.endswith("s") else t)
    return toks


def _tok_eq(x: str, y: str) -> bool:
    # "doc" ~ "documentation", "spec" ~ "specification": a 3+ char prefix counts as the same word.
    return x == y or (min(len(x), len(y)) >= 3 and (x.startswith(y) or y.startswith(x)))


def similarity(a: str, b: str) -> float:
    na, nb = _norm_what(a), _norm_what(b)
    ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    ta, tb = _tokens(a), _tokens(b)
    shared = sum(1 for x in ta if any(_tok_eq(x, y) for y in tb))
    union = len(ta) + len(tb) - shared
    jac = shared / union if (ta and tb and union) else 0.0
    # Scale the token score onto the ratio's threshold so one number decides.
    return max(ratio, jac * MATCH_RATIO / MATCH_JACCARD if jac >= MATCH_JACCARD else jac)


def find_match(con: sqlite3.Connection, person: str, what: str,
               direction: str = "promised") -> Optional[Dict[str, Any]]:
    pk = person_key(person)
    best, best_score = None, 0.0
    marks = ",".join("?" * len(MATCHABLE_STATUSES))
    for r in con.execute(f"SELECT * FROM obligations WHERE status IN ({marks})", MATCHABLE_STATUSES):
        if not _same_person(pk, r["person_key"]) or not _same_side(direction, r["direction"]):
            continue
        s = similarity(what, r["what"])
        if s >= MATCH_RATIO and s > best_score:
            best, best_score = dict(r), s
    return {"row": best, "score": best_score} if best else None


# --------------------------------------------------------------------------- writes

def _new_id(person: str, what: str, source_ref: str) -> str:
    h = hashlib.sha256(f"{person_key(person)}|{_norm_what(what)}|{source_ref}".encode()).hexdigest()
    return "obl_" + h[:12]


def record(*, person: str, what: str, direction: str, source: str, source_ref: str,
           ts: Optional[int] = None, excerpt: str = "", sender: Optional[str] = None,
           label: Optional[str] = None, by_when: Optional[str] = None,
           owning_agent: Optional[str] = None, offer: Optional[str] = None,
           match_id: Optional[str] = None, now: Optional[int] = None,
           path: Optional[str] = None) -> Dict[str, Any]:
    """Record one sighting of an obligation. Returns {"id", "attached", "new_evidence"}.

    The same `source_ref` twice is a no-op. A sighting that matches an open row (explicit
    `match_id`, else same person + similar `what`) ATTACHES its evidence to that row and is
    logged in attach_log; otherwise it becomes a new row."""
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS}, not {direction!r}")
    if direction == "owed":
        offer, owning_agent = None, None   # tracked and reminded, never offered
    now = int(now if now is not None else time.time())
    con = connect(path)
    try:
        with con:
            hit = con.execute("SELECT obligation_id FROM evidence WHERE source_ref=?",
                              (source_ref,)).fetchone()
            if hit:
                return {"id": hit[0], "attached": False, "new_evidence": False}
            target, method, score = None, None, None
            if match_id:
                r = con.execute("SELECT * FROM obligations WHERE id=?", (match_id,)).fetchone()
                if (r is not None and r["status"] in MATCHABLE_STATUSES
                        and _same_side(direction, r["direction"])):
                    target, method, score = dict(r), "explicit", None
            if target is None:
                m = find_match(con, person, what, direction)
                if m:
                    target, method, score = m["row"], "similarity", m["score"]
            if target is None:
                oid = _new_id(person, what, source_ref)
                con.execute(
                    "INSERT INTO obligations (id, person, person_key, what, direction, by_when,"
                    " owning_agent, offer, status, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?, 'open', ?, ?)",
                    (oid, person, person_key(person), what, direction, by_when,
                     owning_agent if offer else None, offer or None, now, now))
                attached = False
            else:
                oid = target["id"]
                # Fill gaps only; an existing card's offer is never rewritten.
                sets, vals = ["updated_at=?"], [now]
                if not target.get("by_when") and by_when:
                    sets.append("by_when=?"); vals.append(by_when)
                if not target.get("card_id") and not target.get("offer") and offer:
                    sets += ["offer=?", "owning_agent=?"]; vals += [offer, owning_agent]
                con.execute(f"UPDATE obligations SET {', '.join(sets)} WHERE id=?", (*vals, oid))
                con.execute("INSERT INTO attach_log (obligation_id, source, source_ref, method, score, at)"
                            " VALUES (?,?,?,?,?,?)", (oid, source, source_ref, method, score, now))
                attached = True
            con.execute("INSERT INTO evidence (obligation_id, source, source_ref, sender, label, ts,"
                        " excerpt, added_at) VALUES (?,?,?,?,?,?,?,?)",
                        (oid, source, source_ref, sender or person, label, ts, excerpt or "", now))
        return {"id": oid, "attached": attached, "new_evidence": True}
    finally:
        con.close()


def _set(oid: str, path: Optional[str] = None, **cols) -> None:
    cols["updated_at"] = int(time.time())
    con = connect(path)
    try:
        with con:
            n = con.execute(f"UPDATE obligations SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?",
                            (*cols.values(), oid)).rowcount
        if n != 1:
            raise KeyError(f"no obligation {oid}")
    finally:
        con.close()


def mark_offered(oid: str, card_id: str, path: Optional[str] = None) -> None:
    _set(oid, path, status="offered", card_id=card_id)


def mark_declined(oid: str, path: Optional[str] = None) -> None:
    _set(oid, path, status="declined")


def mark_handed(oid: str, path: Optional[str] = None) -> None:
    _set(oid, path, status="handed")


def mark_delivered(oid: str, result_card_id: str, result_ref: str = "",
                   path: Optional[str] = None) -> None:
    _set(oid, path, status="delivered", result_card_id=result_card_id, result_ref=result_ref)


def mark_done(oid: str, path: Optional[str] = None) -> None:
    _set(oid, path, status="done")


def mark_dropped(oid: str, path: Optional[str] = None) -> None:
    _set(oid, path, status="dropped")


def claim_reminder(oid: str, *, by: str, path: Optional[str] = None) -> bool:
    """Claim the one overdue reminder for a row, for filer `by`. True when the row is still open,
    unreminded and unclaimed (or already claimed by `by`: a filer that crashed between claim and
    filing re-claims it on its next run). Another filer never gets it. File with an idempotent key
    (`remind:<id>` as the card op_key), then `mark_reminded`."""
    marks = ",".join("?" * len(REMINDABLE_STATUSES))
    con = connect(path)
    try:
        with con:
            n = con.execute(f"UPDATE obligations SET reminder_claim=?, updated_at=? WHERE id=?"
                            f" AND reminded_at IS NULL AND status IN ({marks})"
                            " AND (reminder_claim IS NULL OR reminder_claim=?)",
                            (by, int(time.time()), oid, *REMINDABLE_STATUSES, by)).rowcount
        return n == 1
    finally:
        con.close()


def mark_reminded(oid: str, path: Optional[str] = None) -> None:
    """The reminder card is filed: never another one for this row."""
    _set(oid, path, reminded_at=int(time.time()))


# --------------------------------------------------------------------------- reads

_PUBLIC_COLS = ("id, person, what, direction, by_when, owning_agent, offer, status, card_id,"
                " result_card_id, result_ref, reminded_at, created_at, updated_at")


def get(oid: str, path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    con = connect(path)
    try:
        r = con.execute(f"SELECT {_PUBLIC_COLS} FROM obligations WHERE id=?", (oid,)).fetchone()
        return dict(r) if r else None
    finally:
        con.close()


def by_card(card_id: str, path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    con = connect(path)
    try:
        r = con.execute(f"SELECT {_PUBLIC_COLS} FROM obligations WHERE card_id=? OR result_card_id=?",
                        (card_id, card_id)).fetchone()
        return dict(r) if r else None
    finally:
        con.close()


def open_obligations(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """The tracking list (briefing / "give me my update"). Paraphrases only, no excerpts."""
    con = connect(path)
    try:
        marks = ",".join("?" * len(OPEN_STATUSES))
        rows = con.execute(f"SELECT {_PUBLIC_COLS} FROM obligations WHERE status IN ({marks})"
                           " ORDER BY COALESCE(by_when, '9999'), created_at", OPEN_STATUSES)
        return [dict(r) for r in rows]
    finally:
        con.close()


def needing_card(path: Optional[str] = None, *,
                 source_prefix: Optional[str] = None) -> List[Dict[str, Any]]:
    """Rows an agent can act on that have never had a card. With `source_prefix`, only rows
    FIRST seen by that source: each source's filing loop files its own rows, so two loops
    never card the same obligation."""
    con = connect(path)
    try:
        sql = (f"SELECT {_PUBLIC_COLS} FROM obligations o WHERE status='open'"
               " AND offer IS NOT NULL AND card_id IS NULL")
        args: tuple = ()
        if source_prefix:
            sql += (" AND (SELECT source FROM evidence e WHERE e.obligation_id=o.id"
                    " ORDER BY e.id LIMIT 1) LIKE ?")
            args = (source_prefix + "%",)
        rows = con.execute(sql + " ORDER BY created_at", args)
        return sorted((dict(r) for r in rows), key=_card_rank)
    finally:
        con.close()


def _card_rank(row: Dict[str, Any]):
    """Filing order: promised before asked, a deliverable before other work, dated before undated."""
    verb = (_norm_what(row["what"]).split() or [""])[0]
    return (row["direction"] != "promised", verb not in DELIVERABLE_VERBS, not row["by_when"],
            row["created_at"])


def _deadline(by_when: Optional[str], tz: str) -> Optional[float]:
    """An ISO date runs to the end of that local day; an ISO datetime is exact; anything else
    ("next week") has no deadline and is never reminded."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    s = (by_when or "").strip()
    try:
        if re.fullmatch(r"\d{4}-?\d{2}-?\d{2}", s):   # a date alone, dashed or compact
            d = datetime.strptime(s.replace("-", ""), "%Y%m%d").replace(tzinfo=ZoneInfo(tz)) + timedelta(days=1)
        else:
            d = datetime.fromisoformat(s)
            if d.tzinfo is None:
                d = d.replace(tzinfo=ZoneInfo(tz))
    except ValueError:
        return None
    return d.timestamp()


def needing_reminder(path: Optional[str] = None, *, now: Optional[float] = None,
                     tz: Optional[str] = None, source_prefix: Optional[str] = None,
                     claimer: Optional[str] = None) -> List[Dict[str, Any]]:
    """Open rows (any direction) past their stated deadline that were never reminded: one reminder
    per row. With `source_prefix`, only rows FIRST seen by that source (one filer per row). Rows
    another filer has claimed are left out; with `claimer`, that filer's own unfinished claims
    come back so it can finish them."""
    tz = tz or os.environ.get("OWNER_TZ") or "America/Cancun"
    now = now if now is not None else time.time()
    con = connect(path)
    try:
        marks = ",".join("?" * len(REMINDABLE_STATUSES))
        sql = (f"SELECT {_PUBLIC_COLS} FROM obligations o WHERE status IN ({marks})"
               " AND reminded_at IS NULL AND by_when IS NOT NULL"
               " AND (reminder_claim IS NULL OR reminder_claim=?)")
        args: tuple = (*REMINDABLE_STATUSES, claimer or "")
        if source_prefix:
            sql += (" AND (SELECT source FROM evidence e WHERE e.obligation_id=o.id"
                    " ORDER BY e.id LIMIT 1) LIKE ?")
            args += (source_prefix + "%",)
        rows = con.execute(sql + " ORDER BY created_at", args)
        out = []
        for r in rows:
            due = _deadline(r["by_when"], tz)
            if due is not None and now >= due:
                out.append(dict(r))
        return out
    finally:
        con.close()


def evidence(oid: str, path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Card-filer only: includes the real excerpt."""
    con = connect(path)
    try:
        rows = con.execute("SELECT source, source_ref, sender, label, ts, excerpt FROM evidence"
                           " WHERE obligation_id=? ORDER BY COALESCE(ts, added_at), id", (oid,))
        return [dict(r) for r in rows]
    finally:
        con.close()


def attach_log(oid: str, path: Optional[str] = None) -> List[Dict[str, Any]]:
    con = connect(path)
    try:
        rows = con.execute("SELECT source, source_ref, method, score, at FROM attach_log"
                           " WHERE obligation_id=? ORDER BY id", (oid,))
        return [dict(r) for r in rows]
    finally:
        con.close()


def in_quiet_hours(now: Optional[float] = None, tz: Optional[str] = None) -> bool:
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(tz or os.environ.get("OWNER_TZ") or "America/Cancun")
    dt = datetime.fromtimestamp(now if now is not None else time.time(), zone)
    minute = dt.hour * 60 + dt.minute
    return minute >= QUIET_START_MIN or minute < QUIET_END_MIN


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="the owner's commitment ledger (paraphrases only)")
    ap.add_argument("cmd", choices=["list"])
    ap.parse_args(argv)
    print(json.dumps(open_obligations(), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
