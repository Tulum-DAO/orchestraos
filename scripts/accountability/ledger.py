"""Commitment ledger: ONE register of the owner's obligations across calls, messages and email.

The owner's ask: keep track of every obligation they say they will do, or are asked to do. One
row per obligation (person, what, by when, promised|asked, owning agent, evidence from every
source). The open list IS the tracking: the morning briefing and "give me my update" read
`open_obligations()`.

Cards (gm contract v2; NO quota anywhere):
  * a row gets a card only when an agent can really act on it (`offer` is set);
  * one card per obligation, ever: a second source attaches its evidence to the existing row;
  * quiet hours (22:00-07:30 local) hold a card until morning, they never cap anything.

Overdue: the SAME card is re-pushed in place ("still open: ..."), once at overdue and then no
more often than every 3 days (`reminders_due` / `mark_reminded`); it also leads the daily update.
Every row is work or personal (`kind`); `render_update()` groups them.

Lifecycle: open -> offered -> handed -> delivered [-> reply_offered] -> done; declined / dropped are terminal for
cards (a declined row stays on the list). offered = card asks "want <agent> to <work>?";
handed = the owner said yes and the owning agent has the task; delivered = the result card
(finished work, plus a reply to the sender when a message spawned it) is with the owner.
Nothing here acts as the owner.

Privacy: `what` / `offer` are short paraphrases any reader may show. `evidence.excerpt` holds the
real message or transcript text for the owner's own card, the brief handed to the agent he said yes to,
and friday's read-only peer API (the owner's answer 2026-12-19: friday reads everything, excerpts capped at
2,000 chars). No other reader quotes it. Excluded from every reader but the owner's own cards: anything
under the private-app marker, voice-assistant calls, and personal post-call recordings (`source='postcall'`
evidence whose `source_category` is fragment / media / ad / NULL; docs/DESIGN_obligations-ledger.md Privacy).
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

try:
    from . import wording
except ImportError:  # loaded by path (postcall, peer_api)
    import wording  # type: ignore

DEFAULT_DB = "~/.orchestra/state/accountability/obligations.db"
QUIET_START_MIN = 22 * 60
QUIET_END_MIN = 7 * 60 + 30
OPEN_STATUSES = ("open", "offered", "declined", "handed", "delivered", "reply_offered")
MATCHABLE_STATUSES = ("open", "offered", "declined", "handed")
# Finished work still absorbs a follow-up about the SAME thing for a while (Shaw 2026-12-01: a
# second message from a contact re-carded work already delivered). Older than the window = a new ask.
FINISHED_STATUSES = ("delivered", "reply_offered")  # done = the outside act happened: a new sighting is new work
FOLLOW_UP_WINDOW_S = 14 * 86400
MATCH_RATIO = 0.72      # difflib ratio on normalised `what`
MATCH_JACCARD = 0.5     # content-token overlap on `what`
REMINDER_EVERY_S = 3 * 86400   # overdue: re-push the SAME card at overdue, then at most every 3 days
REMIND_STATUSES = ("offered", "declined")  # the owner's move; a handed row is the agent's
# A meeting ends when its time passes, card or not. A handed row stays: an agent is already on it.
EVENT_CLOSE_STATUSES = ("open", "offered", "declined")
# Finished work whose reply waits on the owner to send it is his move too; it re-pushes the
# RESULT card (the one holding the reply), not the answered offer card.
REMIND_RESULT_STATUSES = ("reply_offered",)
DIRECTIONS = ("promised", "asked", "owed")
# No counterpart was known. record() will replace this on attach when a sighting names
# someone. A real name is never replaced by a different source.
UNKNOWN_PERSON = "someone you mentioned"
# A promised deliverable leads the filing order (the owner's example: API docs promised on a call).
DELIVERABLE_VERBS = {"draft", "send", "write", "review", "share", "deliver", "finish", "email"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS obligations (
  id            TEXT PRIMARY KEY,
  person        TEXT NOT NULL,
  person_key    TEXT NOT NULL,
  what          TEXT NOT NULL,
  direction     TEXT NOT NULL CHECK (direction IN ('promised','asked','owed')),
  kind          TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ('work','personal')),
  by_when       TEXT,
  owning_agent  TEXT,
  offer         TEXT,
  status        TEXT NOT NULL DEFAULT 'open',
  card_id       TEXT,
  result_card_id TEXT,
  result_ref    TEXT,
  last_reminded_at INTEGER,
  event         INTEGER NOT NULL DEFAULT 0,
  revision      INTEGER NOT NULL DEFAULT 0,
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
  added_at      INTEGER NOT NULL,
  source_category TEXT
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
-- dispatch_attempt v1 (ARTURO-V3 P0.4): one correlated hand-off per (obligation, revision). The register
-- creates it; accountability/dispatch.py owns every read and write of it (docs/DESIGN_p04-dispatch-receipts.md).
CREATE TABLE IF NOT EXISTS dispatch_attempt (
  attempt_id      TEXT PRIMARY KEY,
  obligation_id   TEXT NOT NULL,
  revision        INTEGER NOT NULL,
  job_id          TEXT,
  source          TEXT NOT NULL,
  recipient       TEXT NOT NULL,
  state           TEXT NOT NULL,
  seq             INTEGER NOT NULL DEFAULT 0,
  msg_id          TEXT,
  dispatched_at   INTEGER,
  receipt_at      INTEGER,
  due_sent        TEXT,
  accepted_at     INTEGER,
  accepted_by     TEXT,
  rejected_at     INTEGER,
  reason          TEXT,
  result_ref      TEXT,
  delivered_at    INTEGER,
  verified_at     INTEGER,
  verify_ok       INTEGER,
  verify_evidence TEXT,
  reply_seen      TEXT NOT NULL DEFAULT '[]',
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS dispatch_attempt_one_live ON dispatch_attempt(obligation_id, revision)
  WHERE state IN ('queued','dispatched','accepted','in_progress','blocked','delivered','verified');
CREATE INDEX IF NOT EXISTS dispatch_attempt_msg ON dispatch_attempt(msg_id);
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
    have = {r[1] for r in con.execute("PRAGMA table_info(obligations)")}
    if "kind" not in have:
        con.execute("ALTER TABLE obligations ADD COLUMN kind TEXT NOT NULL DEFAULT 'work'")
    if "last_reminded_at" not in have:
        con.execute("ALTER TABLE obligations ADD COLUMN last_reminded_at INTEGER")
    if "event" not in have:
        con.execute("ALTER TABLE obligations ADD COLUMN event INTEGER NOT NULL DEFAULT 0")
    if "revision" not in have:   # the ask's version: bumped only by revise() (dispatch_attempt v1)
        con.execute("ALTER TABLE obligations ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
    if "source_category" not in {r[1] for r in con.execute("PRAGMA table_info(evidence)")}:
        _add_column(con, "evidence", "source_category", "TEXT")
    _widen_direction(con)
    return con


def _add_column(con: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """ALTER TABLE ADD COLUMN that a concurrent first connect may have won: intake, postcall,
    client_brief and friday's peer API all open this file, so two of them can both see the column
    missing. The loser's "duplicate column name" is the column being there."""
    try:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    except sqlite3.OperationalError as e:
        if "duplicate column name" not in str(e):
            raise


def _widen_direction(con: sqlite3.Connection) -> None:
    """A register made before `owed` is rebuilt in place (SQLite cannot widen a CHECK), keeping
    every row and every column it already had (kind, last_reminded_at, event included)."""
    sql = con.execute("SELECT sql FROM sqlite_master WHERE name='obligations'").fetchone()[0]
    if "'owed'" in sql:
        return
    con.execute("BEGIN IMMEDIATE")
    try:
        sql = con.execute("SELECT sql FROM sqlite_master WHERE name='obligations'").fetchone()[0]
        if "'owed'" in sql:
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

def raw_key(name: str) -> str:
    """The spelling's own key, before the person spine (persons.person_alias) is consulted."""
    s = (name or "").strip().lower()
    digits = re.sub(r"\D", "", s)
    if digits and len(digits) >= 7 and not re.search(r"[a-z]", s):
        return digits[-10:]  # a phone number: compare the national part
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", s)).strip()


def person_key(name: str, path: Optional[str] = None) -> str:
    """The canonical key: a known alias ("Dana", "Dana Reyz") maps to its person ("dana reyes"), by the
    aliases of the register at `path` (default: the live one)."""
    k = raw_key(name)
    try:
        from . import persons
    except ImportError:  # run as a script
        import persons  # type: ignore
    return persons.alias_map(path).get(k, k)


def _con_path(con: sqlite3.Connection) -> Optional[str]:
    r = con.execute("PRAGMA database_list").fetchone()
    return (r[2] if r else None) or None


def _same_person(a: str, b: str) -> bool:
    # Exact name only: a bare "Quinn" never joins "Quinn Lee" by itself (a writer that knows they
    # are the same person passes match_id).
    return bool(a) and a == b


def _same_side(a: str, b: str) -> bool:
    """owed (someone owes the owner) never joins the owner's own promised/asked rows."""
    return (a == "owed") == (b == "owed")


def _norm_what(what: str) -> str:
    # Day words and the dates record() pins them to never count toward a match: two different asks
    # on one day must not look alike, and a stored "tomorrow" still matches its pinned repeat.
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", wording.strip_days(what or "").lower())).strip()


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


def _last_seen(con: sqlite3.Connection, oid: str) -> int:
    """Newest REAL evidence: follow-ups absorbed by a finished row never extend its window (else
    a weekly ask restarts the 14 days forever and every repeat is lost)."""
    r = con.execute("SELECT MAX(ts) FROM evidence e WHERE obligation_id=? AND NOT EXISTS ("
                    " SELECT 1 FROM attach_log a WHERE a.obligation_id=e.obligation_id"
                    " AND a.source_ref=e.source_ref AND a.method='follow_up')", (oid,)).fetchone()
    return int(r[0] or 0)


def _can_absorb(con: sqlite3.Connection, r: Any, ts: Optional[int]) -> bool:
    if r["status"] in MATCHABLE_STATUSES:
        return True
    if r["status"] in FINISHED_STATUSES and ts is not None:
        return abs(int(ts) - _last_seen(con, r["id"])) <= FOLLOW_UP_WINDOW_S
    return False


def find_match(con: sqlite3.Connection, person: str, what: str,
               direction: str = "promised", ts: Optional[int] = None,
               exclude: Optional[str] = None) -> Optional[Dict[str, Any]]:
    pk = person_key(person, _con_path(con))
    own = raw_key(person)   # a row put back under its own spelling (persons.undo) while the alias stays live
    best, best_score = None, 0.0
    sts = MATCHABLE_STATUSES + FINISHED_STATUSES
    marks = ",".join("?" * len(sts))
    for r in con.execute(f"SELECT * FROM obligations WHERE status IN ({marks})", sts):
        if r["id"] == exclude or not (_same_person(pk, r["person_key"]) or _same_person(own, r["person_key"])) \
                or not _same_side(direction, r["direction"]) or not _can_absorb(con, r, ts):
            continue
        s = similarity(what, r["what"])
        if s >= MATCH_RATIO and s > best_score:
            best, best_score = dict(r), s
    return {"row": best, "score": best_score} if best else None


# --------------------------------------------------------------------------- writes

def _named_person(name: str, path: Optional[str] = None) -> bool:
    """A real counterpart: not blank, and not the neutral placeholder."""
    s = (name or "").strip()
    return bool(s) and person_key(s, path) != person_key(UNKNOWN_PERSON, path)


def _take_person(stored: str, sighted: str, replace_person: bool, path: Optional[str] = None) -> bool:
    """The placeholder yields to a real name. A real name changes only when the caller
    says this sighting is the authority for the counterpart."""
    if not _named_person(sighted, path) or person_key(stored or "", path) == person_key(sighted, path):
        return False
    if person_key(stored or "", path) == person_key(UNKNOWN_PERSON, path):
        return True
    return bool(replace_person)


def _new_id(person: str, what: str, source_ref: str, path: Optional[str] = None) -> str:
    h = hashlib.sha256(f"{person_key(person, path)}|{_norm_what(what)}|{source_ref}".encode()).hexdigest()
    return "obl_" + h[:12]


def record(*, person: str, what: str, direction: str, source: str, source_ref: str,
           ts: Optional[int] = None, excerpt: str = "", sender: Optional[str] = None,
           label: Optional[str] = None, by_when: Optional[str] = None, kind: str = "work",
           owning_agent: Optional[str] = None, offer: Optional[str] = None,
           match_id: Optional[str] = None, now: Optional[int] = None,
           path: Optional[str] = None, similar: bool = True,
           replace_person: bool = False, event: bool = False,
           source_category: Optional[str] = None) -> Dict[str, Any]:
    """Record one sighting of an obligation. Returns {"id", "attached", "new_evidence"}.

    The same `source_ref` twice is a no-op. A sighting that matches an open row (explicit
    `match_id`, else same person + similar `what`) ATTACHES its evidence to that row and is
    logged in attach_log; otherwise it becomes a new row. `similar=False` skips the same-person
    fallback: the caller already chose (`match_id` or a new row). Attaching replaces
    `UNKNOWN_PERSON` when this sighting names someone, and `person_key` follows. A real name
    stays unless `replace_person` (the caller is the authority for that counterpart).
    `source_category` is the source recording's category (postcall: Pocket's meta.json value) and is
    stored on this sighting's evidence row only; message sources pass nothing (NULL)."""
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS}, not {direction!r}")
    if direction == "owed":
        offer, owning_agent = None, None   # tracked and reminded, never offered
    if kind not in ("work", "personal"):
        raise ValueError(f"kind must be work|personal, not {kind!r}")
    now = int(now if now is not None else time.time())
    con = connect(path)
    try:
        with con:
            hit = con.execute("SELECT obligation_id FROM evidence WHERE source_ref=?",
                              (source_ref,)).fetchone()
            if hit:
                return {"id": hit[0], "attached": False, "new_evidence": False}
            target, method, score = None, None, None
            seen = ts if ts is not None else now   # no sighting time: it is being seen now
            # "tomorrow" is only true on the day it was said: pin it to its date. A forward word
            # (today/tonight/tomorrow) is the by-when when the caller named none; a past one never is.
            what, named = wording.absolutize(what, seen)
            by_when = by_when or named
            if match_id:
                r = con.execute("SELECT * FROM obligations WHERE id=?", (match_id,)).fetchone()
                if (r is not None and _can_absorb(con, r, seen)
                        and _same_side(direction, r["direction"])):
                    target, method, score = dict(r), "explicit", None
            if target is None and similar:
                m = find_match(con, person, what, direction, ts=seen)
                if m:
                    target, method, score = m["row"], "similarity", m["score"]
            if target is not None and target["status"] in FINISHED_STATUSES:
                method = "follow_up"   # never extends the finished row's window (_last_seen)
            if target is None:
                oid = _new_id(person, what, source_ref, path)
                con.execute(
                    "INSERT INTO obligations (id, person, person_key, what, direction, kind, by_when,"
                    " owning_agent, offer, status, event, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?, 'open', ?, ?, ?)",
                    (oid, person, person_key(person, path), what, direction, kind, by_when,
                     owning_agent if offer else None, offer or None, 1 if event else 0, now, now))
                attached = False
            else:
                oid = target["id"]
                # Fill gaps only; an existing card's offer is never rewritten.
                # The placeholder takes a real name. Another source never replaces one.
                sets, vals = ["updated_at=?"], [now]
                if _take_person(target.get("person") or "", person, replace_person, path):
                    sets += ["person=?", "person_key=?"]
                    vals += [person, person_key(person, path)]
                if not target.get("by_when") and by_when:
                    sets.append("by_when=?"); vals.append(by_when)
                # A later sighting can be the first time the row has a deadline. Flag it then.
                # An event flag already set is never cleared.
                stored_when = target.get("by_when") or by_when
                if not target.get("event") and is_event(target.get("what") or "", stored_when):
                    sets.append("event=?"); vals.append(1)
                if not target.get("card_id") and not target.get("offer") and offer:
                    sets += ["offer=?", "owning_agent=?"]; vals += [offer, owning_agent]
                con.execute(f"UPDATE obligations SET {', '.join(sets)} WHERE id=?", (*vals, oid))
                con.execute("INSERT INTO attach_log (obligation_id, source, source_ref, method, score, at)"
                            " VALUES (?,?,?,?,?,?)", (oid, source, source_ref, method, score, now))
                attached = True
            con.execute("INSERT INTO evidence (obligation_id, source, source_ref, sender, label, ts,"
                        " excerpt, added_at, source_category) VALUES (?,?,?,?,?,?,?,?,?)",
                        (oid, source, source_ref, sender or person, label, ts, excerpt or "", now,
                         source_category))
        return {"id": oid, "attached": attached, "new_evidence": True}
    finally:
        con.close()


def _end_live(con: sqlite3.Connection, oid: str, to: str, reason: str) -> int:
    """End the row's live dispatch attempts inside the caller's transaction (dispatch_attempt v1). Before
    accountability.dispatch exists there can be no attempts, so there is nothing to end."""
    try:
        from . import dispatch
    except ImportError:
        try:
            import dispatch  # type: ignore
        except ImportError:
            return 0
    return dispatch.end_live(con, oid, to, reason)


def _set(oid: str, path: Optional[str] = None, _end: Optional[tuple] = None, **cols) -> None:
    cols["updated_at"] = int(time.time())
    con = connect(path)
    try:
        with con:
            n = con.execute(f"UPDATE obligations SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?",
                            (*cols.values(), oid)).rowcount
            if n == 1 and _end:
                _end_live(con, oid, *_end)
        if n != 1:
            raise KeyError(f"no obligation {oid}")
    finally:
        con.close()


def mark_offered(oid: str, card_id: str, path: Optional[str] = None) -> None:
    _set(oid, path, status="offered", card_id=card_id)


def mark_offered_if(oid: str, card_id: str, *, offer: str, owning_agent: str,
                    expect_status: str = "open", expect_card: Optional[str] = None,
                    path: Optional[str] = None) -> bool:
    """Link a card ONLY if the row is still in the state the card was filed for (default: open, no
    card). False when another filer got there first or the row moved: the caller retires its card."""
    con = connect(path)
    try:
        with con:
            n = con.execute("UPDATE obligations SET offer=?, owning_agent=?, card_id=?, status='offered',"
                            " updated_at=? WHERE id=? AND status=? AND card_id IS ?",
                            (offer, owning_agent, card_id, int(time.time()), oid, expect_status,
                             expect_card)).rowcount
        return n == 1
    finally:
        con.close()


def reassign(oid: str, seat: str, *, expect_card: Optional[str] = None,
             statuses: tuple = MATCHABLE_STATUSES, path: Optional[str] = None) -> bool:
    """Move a row to another owning seat ONLY if it still carries the card the caller read and its
    status is one of `statuses` (default: work not finished, open / offered / declined / handed; a
    caller may narrow it, never widen it). False when the row moved meanwhile.
    The stored `offer` text is left as it is; a caller that re-cards writes a new one. When the owning seat
    really changes, the old recipient's live dispatch attempts are cancelled in the same transaction."""
    statuses = tuple(statuses)
    if not statuses or not set(statuses) <= set(MATCHABLE_STATUSES):
        raise ValueError(f"statuses must be a subset of {MATCHABLE_STATUSES}, not {statuses!r}")
    marks = ",".join("?" * len(statuses))
    con = connect(path)
    try:
        with con:
            was = con.execute("SELECT owning_agent FROM obligations WHERE id=?", (oid,)).fetchone()
            n = con.execute(f"UPDATE obligations SET owning_agent=?, updated_at=? WHERE id=?"
                            f" AND status IN ({marks}) AND card_id IS ?",
                            (seat, int(time.time()), oid, *statuses, expect_card)).rowcount
            if n == 1 and was is not None and was[0] != seat:   # the old recipient can no longer accept or deliver
                _end_live(con, oid, "cancelled", f"reassigned:{seat}"[:200])
        return n == 1
    finally:
        con.close()


def mark_declined(oid: str, path: Optional[str] = None) -> None:
    _set(oid, path, status="declined")


def mark_handed(oid: str, path: Optional[str] = None) -> None:
    _set(oid, path, status="handed")


def mark_delivered(oid: str, result_card_id: str, result_ref: str = "",
                   path: Optional[str] = None) -> None:
    _set(oid, path, _end=("cancelled", "row_delivered"), status="delivered", result_card_id=result_card_id,
         result_ref=result_ref)


def mark_reply_offered(oid: str, path: Optional[str] = None) -> None:
    """The result card also carries the exact reply to the sender (gm: reply_offered)."""
    _set(oid, path, status="reply_offered")


def mark_done(oid: str, path: Optional[str] = None) -> None:
    _set(oid, path, _end=("cancelled", "row_done"), status="done")


def mark_dropped(oid: str, path: Optional[str] = None) -> None:
    _set(oid, path, _end=("cancelled", "row_dropped"), status="dropped")


_DUE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _require_due_date(by_when: object) -> str:
    if not isinstance(by_when, str) or _DUE_DATE.fullmatch(by_when) is None:
        raise ValueError(f"by_when must be YYYY-MM-DD, not {by_when!r}")
    try:
        datetime.strptime(by_when, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"by_when must be YYYY-MM-DD, not {by_when!r}") from None
    return by_when


def _due_source_ref(con: sqlite3.Connection, oid: str, by_when: str, now: int) -> str:
    base = f"due:{oid}:{by_when}:{now}"
    ref = base
    n = 0
    while con.execute("SELECT 1 FROM evidence WHERE source_ref=?", (ref,)).fetchone():
        n += 1
        ref = f"{base}:{n}"
    return ref


def _revise_in(con: sqlite3.Connection, oid: str, why: str, now: int) -> Optional[int]:
    if con.execute("UPDATE obligations SET revision=revision+1, updated_at=? WHERE id=?", (now, oid)).rowcount != 1:
        return None
    n = con.execute("SELECT revision FROM obligations WHERE id=?", (oid,)).fetchone()[0]
    _end_live(con, oid, "superseded", f"revised:{n}:{why}"[:200])
    return n


def revise(oid: str, why: str, now: Optional[int] = None, path: Optional[str] = None) -> Optional[int]:
    """The ask itself changed (a reworked deliverable, a different ask): bump the row's revision and supersede its
    live dispatch attempts (their reason carries `why`). A moved date is not a new ask: update_due never revises, and
    dispatch tells the recipient about the new date instead. Returns the new revision, or None for a missing row. Never called by
    housekeeping (alias moves, wording repairs, record()'s by-when gap fill): those are not a new ask."""
    now_i = int(now if now is not None else time.time())
    con = connect(path)
    try:
        with con:
            return _revise_in(con, oid, why, now_i)
    finally:
        con.close()


def update_due(oid: str, by_when: str, evidence: str = "", now: Optional[int] = None,
               path: Optional[str] = None) -> bool:
    """Overwrite by_when on an open row. Returns True when the row changed.

    by_when is YYYY-MM-DD; anything else raises ValueError. A done row, a dropped
    row, or a missing id returns False and writes nothing. The same date again is
    a no-op. A later date clears last_reminded_at; an earlier date keeps it.
    Non-empty evidence is attached the same way record() attaches a follow-up
    (one evidence row and one attach_log row). No new table.
    """
    by_when = _require_due_date(by_when)
    now_i = int(now if now is not None else time.time())
    con = connect(path)
    try:
        with con:
            row = con.execute("SELECT * FROM obligations WHERE id=?", (oid,)).fetchone()
            if row is None or row["status"] not in OPEN_STATUSES:
                return False
            if row["by_when"] == by_when:
                return False
            later = bool(row["by_when"]) and by_when > row["by_when"]
            flag = (not row["event"] and is_event(row["what"], by_when))
            if later:
                con.execute(
                    "UPDATE obligations SET by_when=?, updated_at=?, last_reminded_at=NULL"
                    + (", event=1" if flag else "") + " WHERE id=?",
                    (by_when, now_i, oid))
            else:
                con.execute(
                    "UPDATE obligations SET by_when=?, updated_at=?"
                    + (", event=1" if flag else "") + " WHERE id=?",
                    (by_when, now_i, oid))
            if evidence:
                ref = _due_source_ref(con, oid, by_when, now_i)
                con.execute(
                    "INSERT INTO attach_log (obligation_id, source, source_ref, method, score, at)"
                    " VALUES (?,?,?,?,?,?)",
                    (oid, "due", ref, "explicit", None, now_i))
                con.execute(
                    "INSERT INTO evidence (obligation_id, source, source_ref, sender, label, ts,"
                    " excerpt, added_at) VALUES (?,?,?,?,?,?,?,?)",
                    (oid, "due", ref, row["person"], None, now_i, evidence, now_i))
        return True
    finally:
        con.close()


# --------------------------------------------------------------------------- reads

_PUBLIC_COLS = ("id, person, what, direction, kind, event, by_when, owning_agent, offer, status, card_id,"
                " result_card_id, result_ref, last_reminded_at, revision, created_at, updated_at")


def duplicate_offers(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Rows with a PENDING offer card that are the same obligation as an older row already
    handed, delivered or done: that card offers work that is already happening or finished."""
    con = connect(path)
    try:
        out = []
        for r in con.execute("SELECT * FROM obligations WHERE status='offered' ORDER BY created_at"):
            ts = _last_seen(con, r["id"]) or None
            m = find_match(con, r["person"], r["what"], r["direction"], ts=ts, exclude=r["id"])
            if m and m["row"]["status"] in ("handed",) + FINISHED_STATUSES \
                    and m["row"]["created_at"] <= r["created_at"]:
                out.append({"dup": r["id"], "into": m["row"]["id"], "card_id": r["card_id"]})
        return out
    finally:
        con.close()


def merge(dup: str, into: str, now: Optional[int] = None, path: Optional[str] = None) -> None:
    """Fold a duplicate row into the real one: its evidence moves, the duplicate is dropped."""
    now = int(now if now is not None else time.time())
    con = connect(path)
    try:
        with con:
            merge_in(con, dup, into, now)
    finally:
        con.close()


_EVIDENCE_COLS = "source, source_ref, sender, label, ts, excerpt, added_at, source_category"


def merge_in(con, dup: str, into: str, now: int, keep_owner: bool = False) -> None:
    """merge() inside the caller's open transaction on `con` (the caller checks and commits).
    `keep_owner`: the moved sightings are re-inserted after the target's, so the target's first sighting,
    which decides the source whose loop files its card (needing_card), stays first."""
    for e in con.execute("SELECT source, source_ref FROM evidence WHERE obligation_id=?", (dup,)).fetchall():
        con.execute("INSERT INTO attach_log (obligation_id, source, source_ref, method, score, at)"
                    " VALUES (?,?,?,?,?,?)", (into, e[0], e[1], "merged", None, now))
    if keep_owner:
        moved = con.execute(f"SELECT {_EVIDENCE_COLS} FROM evidence WHERE obligation_id=? ORDER BY id",
                            (dup,)).fetchall()
        con.execute("DELETE FROM evidence WHERE obligation_id=?", (dup,))
        for e in moved:
            con.execute(f"INSERT INTO evidence (obligation_id, {_EVIDENCE_COLS}) VALUES (?,?,?,?,?,?,?,?,?)",
                        (into, *tuple(e)))
    con.execute("UPDATE evidence SET obligation_id=? WHERE obligation_id=?", (into, dup))
    con.execute("UPDATE obligations SET status='dropped', updated_at=? WHERE id=?", (now, dup))
    con.execute("UPDATE obligations SET updated_at=? WHERE id=?", (now, into))
    _end_live(con, dup, "superseded", f"merged_into:{into}")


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
                 source_prefix: Optional[str] = None,
                 now: Optional[float] = None, tz: Optional[str] = None) -> List[Dict[str, Any]]:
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
        rows = [dict(r) for r in con.execute(sql + " ORDER BY created_at", args)]
    finally:
        con.close()
    # A meeting that is already over must not get its first card.
    clock = time.time() if now is None else float(now)
    rows = [r for r in rows
            if not (r.get("event") and r.get("by_when") and _event_passed(r["by_when"], clock, tz))]
    return sorted(rows, key=_card_rank)


def _card_rank(row: Dict[str, Any]):
    """Filing order: promised before asked, a deliverable before other work, dated before undated."""
    verb = (_norm_what(row["what"]).split() or [""])[0]
    return (row["direction"] != "promised", verb not in DELIVERABLE_VERBS, not row["by_when"],
            row["created_at"])


def evidence(oid: str, path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every sighting of a row, with the real excerpt and its `source_category` (the source recording's
    category; NULL for message sources). Readers: the owner's own cards, the brief handed to the agent on
    a yes, and friday's read-only peer API, which filters personal post-call recordings on the stored
    `source_category` (module docstring, Privacy). No other reader quotes the excerpt."""
    con = connect(path)
    try:
        rows = con.execute("SELECT source, source_ref, sender, label, ts, excerpt, source_category FROM evidence"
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


def _today(now: Optional[float], tz: Optional[str]) -> str:
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(tz or os.environ.get("OWNER_TZ") or "America/Cancun")
    return datetime.fromtimestamp(now if now is not None else time.time(), zone).strftime("%Y-%m-%d")


# A meeting the owner attends ends when its time passes. The leading verb decides; a later
# "meeting" or "join" does not. Anything else stays ordinary work.
_EVENT_VERBS = {"attend", "join", "meet"}
_EVENT_PHRASES = ("be at", "go to")
_WORK_VERBS = {"call", "schedule", "book", "arrange", "confirm", "reply", "send"}
_WORK_PHRASES = ("set up",)


def _leading_action(text: str) -> str:
    """The action the line starts with: a phrase, a verb, or the verb after "Name to"."""
    low = " ".join(text.lower().split())
    if low.startswith("shaw "):
        low = low[5:].strip()
        if low.startswith("to "):
            low = low[3:].strip()
    for phrase in _EVENT_PHRASES + _WORK_PHRASES:
        if low == phrase or low.startswith(phrase + " "):
            return phrase
    if re.match(r"^meet\s+(?:(?:the|a|an|our|this|that)\s+)?(?:[a-z0-9'-]+\s+){0,2}?"
                r"(?:deadline|target|goal|quota|requirements?|expectations)\b", low):
        return ""
    word = low.split(" ", 1)[0].strip(".,;:!?") if low else ""
    if word in _EVENT_VERBS or word in _WORK_VERBS:
        return word
    named = re.match(r"[a-z][a-z'-]*\s+to\s+([a-z][a-z'-]*)\b", low)
    if named:
        return named.group(1)
    return ""


def is_event(what: Optional[str], by_when: Optional[str]) -> bool:
    """True only for an obligation to attend a meeting at a known time.

    The time must be set, and the line must lead with attend, join, meet, "be at", or "go to"
    (a leading name, or "Shaw", may sit in front of "to"). Call, schedule, book, arrange,
    confirm, reply, send, and "set up" are work. When the lead is anything else, this is false.
    """
    if by_when is None or not str(by_when).strip():
        return False
    action = _leading_action(what or "")
    return action in _EVENT_VERBS or action in _EVENT_PHRASES


def reminders_due(now: Optional[float] = None, tz: Optional[str] = None,
                  path: Optional[str] = None, *, source_prefix: Optional[str] = None,
                  include_results: bool = False) -> List[Dict[str, Any]]:
    """Rows past their by-when that are the owner's move, due a reminder: never reminded, or last
    reminded REMINDER_EVERY_S ago. A carded row re-pushes the SAME card (never a new one). An `owed`
    row (someone owes the owner) has no offer card, so its first reminder IS its one card
    (`card_id` is NULL until the filer stores it with mark_offered). With `source_prefix`, only
    rows FIRST seen by that source (one filer per row). With `include_results`, reply_offered rows
    come too: their reminder re-pushes the RESULT card, so only its author may file it (re-push is
    author-only; the caller checks). Each row carries `remind_card`: the card to re-push (the
    result card for a reply_offered row, else `card_id`; NULL for an owed row's first reminder)."""
    now = int(now if now is not None else time.time())
    today = _today(now, tz)
    con = connect(path)
    try:
        marks = ",".join("?" * len(REMIND_STATUSES))
        rstatuses = REMIND_RESULT_STATUSES if include_results else ()
        rmarks = ",".join("?" * len(rstatuses)) or "NULL"
        sql = (f"SELECT {_PUBLIC_COLS}, CASE WHEN status IN ({rmarks}) THEN result_card_id"
               " ELSE card_id END AS remind_card FROM obligations o WHERE"
               f" ((status IN ({marks}) AND card_id IS NOT NULL)"
               f"   OR (status IN ({rmarks}) AND result_card_id IS NOT NULL)"
               "   OR (direction='owed' AND status='open' AND card_id IS NULL))"
               " AND by_when IS NOT NULL AND by_when < ?"
               " AND (last_reminded_at IS NULL OR last_reminded_at <= ?)"
               " AND event=0")
        args: tuple = (*rstatuses, *REMIND_STATUSES, *rstatuses, today, now - REMINDER_EVERY_S)
        if source_prefix:
            sql += (" AND (SELECT source FROM evidence e WHERE e.obligation_id=o.id"
                    " ORDER BY e.id LIMIT 1) LIKE ?")
            args += (source_prefix + "%",)
        rows = con.execute(sql + " ORDER BY by_when", args)
        return [dict(r) for r in rows]
    finally:
        con.close()


def _event_passed(by_when: str, now: float, tz: Optional[str]) -> bool:
    """A date-only deadline has passed before today in tz. A local YYYY-MM-DD HH:MM has passed
    once that clock time is behind now. Anything else is left open."""
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(tz or os.environ.get("OWNER_TZ") or "America/Cancun")
    local_now = datetime.fromtimestamp(now, zone)
    s = (by_when or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s < local_now.strftime("%Y-%m-%d")
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?", s)
    if not m:
        return False
    due = datetime(int(m[1]), int(m[2]), int(m[3]), int(m[4]), int(m[5]), int(m[6] or 0), tzinfo=zone)
    return due < local_now


def close_passed_events(now: Optional[float] = None, tz: Optional[str] = None,
                        path: Optional[str] = None, *, source_prefix: Optional[str] = None,
                        ) -> List[Dict[str, Any]]:
    """Mark done every event row that is still the owner's move and whose meeting time has passed.

    Returns those rows as they were (card_id included). A future event and ordinary work stay.
    Date-only by_when passes on the next local day. YYYY-MM-DD HH:MM passes when that local time
    is behind now."""
    now = float(now if now is not None else time.time())
    con = connect(path)
    try:
        marks = ",".join("?" * len(EVENT_CLOSE_STATUSES))
        sql = (f"SELECT {_PUBLIC_COLS} FROM obligations o WHERE event=1"
               f" AND status IN ({marks}) AND by_when IS NOT NULL")
        args: tuple = EVENT_CLOSE_STATUSES
        if source_prefix:
            sql += (" AND (SELECT source FROM evidence e WHERE e.obligation_id=o.id"
                    " ORDER BY e.id LIMIT 1) LIKE ?")
            args += (source_prefix + "%",)
        rows = [dict(r) for r in con.execute(sql, args)]
    finally:
        con.close()
    closed = []
    for row in rows:
        if not _event_passed(row["by_when"], now, tz):
            continue
        _set(row["id"], path, status="done")
        closed.append(row)
    return closed


def mark_reminded(oid: str, now: Optional[float] = None, path: Optional[str] = None) -> None:
    _set(oid, path, last_reminded_at=int(now if now is not None else time.time()))


def render_update(now: Optional[float] = None, tz: Optional[str] = None,
                  path: Optional[str] = None) -> str:
    """The daily update: open obligations grouped work / personal, overdue first. Paraphrases only."""
    today = _today(now, tz)
    rows = open_obligations(path)
    out = []
    for kind in ("work", "personal"):
        group = [r for r in rows if r.get("kind", "work") == kind]
        if not group:
            continue
        group.sort(key=lambda r: (not (r["by_when"] and r["by_when"] < today), r["by_when"] or "9999"))
        out.append(f"{kind.capitalize()} ({len(group)})")
        for r in group:
            late = " OVERDUE" if r["by_when"] and r["by_when"] < today else ""
            due = f" by {r['by_when']}" if r["by_when"] else ""
            verb = "you promised" if r["direction"] == "promised" else "asked of you"
            state = {"handed": " (an agent is on it)", "delivered": " (work is back, on a card)",
                     "reply_offered": " (work + reply on a card)", "declined": " (you're doing it)",
                     "offered": " (offer on a card)"}.get(r["status"], "")
            out.append(f"- {r['person']}: {r['what']}{due}{late} [{verb}]{state}")
    return "\n".join(out) if out else "No open obligations."


def in_quiet_hours(now: Optional[float] = None, tz: Optional[str] = None) -> bool:
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(tz or os.environ.get("OWNER_TZ") or "America/Cancun")
    dt = datetime.fromtimestamp(now if now is not None else time.time(), zone)
    minute = dt.hour * 60 + dt.minute
    return minute >= QUIET_START_MIN or minute < QUIET_END_MIN


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="the owner's commitment ledger (paraphrases only)")
    ap.add_argument("cmd", choices=["list", "update"])
    a = ap.parse_args(argv)
    print(render_update() if a.cmd == "update" else json.dumps(open_obligations(), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
