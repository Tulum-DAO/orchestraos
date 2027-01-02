"""Message lifecycle: one row per message a person sends to a seat, from received to answered (or failed).

The message completion supervisor's store (design r5, P0). Every message a person sends gets (1) an acknowledgement,
(2) the work, (3) a final plain "what got done"; this store is where the system tracks that, keyed by one message id
(`mid`) minted where the runtime accepts the prompt. The ids other paths already give a message (the gateway's gw-,
a steered send's stq_, a held row's msg_, the API's client_send_id) are ALIASES of the one mid, so a second path that
sees the same message links to its row instead of minting another.

States: received -> read -> acknowledged -> working -> answered | superseded | stopped_by_him | held_for_limit | failed.
Every change is one row in `transitions` (the log the design asks for).

One resume budget per message: `spend_resume` is a committed compare-and-set of resume_count 0 -> 1 naming the
attempt, and every voice that would resume a message (the headless resend, a rebuild re-send, the promote wake, the
tmux resume) spends it before it speaks; the loser stays silent. `give_back` returns it at most once, only for the
attempt that spent it, and only when the caller has checked the 5-hour limit fence (design r5 F1).

No message text is stored. `last_step` is a closed label (LAST_STEPS) and transition evidence is ids only: a person's
words never reach this file, a card or an alarm through it. Pure over a data dir passed on every call (never a path
frozen at import), so tests drive it with a temp dir. P0 writes rows and sends nothing.
"""
import json
import os
import re
import secrets
import sqlite3
import time

DB = ("state", "message-lifecycle.db")
ID_PREFIX = "hm_"

STATES = ("received", "read", "acknowledged", "working", "answered", "superseded", "stopped_by_him",
          "held_for_limit", "failed")
TERMINAL = ("answered", "superseded", "stopped_by_him", "failed")
# Where a state may go next. A terminal state goes nowhere.
NEXT = {
    "received": {"read", "acknowledged", "working", "answered", "superseded", "stopped_by_him", "held_for_limit", "failed"},
    "read": {"acknowledged", "working", "answered", "superseded", "stopped_by_him", "held_for_limit", "failed"},
    "acknowledged": {"working", "answered", "superseded", "stopped_by_him", "held_for_limit", "failed"},
    "working": {"answered", "superseded", "stopped_by_him", "held_for_limit", "failed"},
    "held_for_limit": {"working", "answered", "superseded", "stopped_by_him", "failed"},
}
# The closed words a card may say about what the agent was doing (design r5 G4): never item text, never a file name.
LAST_STEPS = ("reading a file", "editing a file", "running a command", "searching", "thinking", "writing the reply")
_TOOL_STEP = {"read": "reading a file", "notebookread": "reading a file", "webfetch": "reading a file",
              "edit": "editing a file", "write": "editing a file", "multiedit": "editing a file",
              "notebookedit": "editing a file", "apply_patch": "editing a file",
              "bash": "running a command", "shell": "running a command", "exec_command": "running a command",
              "grep": "searching", "glob": "searching", "websearch": "searching", "toolsearch": "searching"}
# Evidence values are ids, offsets and short tags, never words.
_EVIDENCE_VALUE = re.compile(r"^[A-Za-z0-9_.:+\-]{1,96}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  mid TEXT PRIMARY KEY,
  seat_root TEXT NOT NULL,
  surface TEXT,
  actor TEXT,
  session_at_delivery TEXT,
  state TEXT NOT NULL,
  received_at REAL NOT NULL,
  read_at REAL, acked_at REAL, acked_by TEXT, working_at REAL, answered_at REAL, failed_at REAL,
  last_step TEXT,
  resume_count INTEGER NOT NULL DEFAULT 0,
  giveback_count INTEGER NOT NULL DEFAULT 0,
  attempt_id TEXT,
  resume_sent_at REAL,
  superseded_by TEXT,
  card_id TEXT,
  reason TEXT
);
CREATE INDEX IF NOT EXISTS messages_open ON messages(seat_root, state);
CREATE TABLE IF NOT EXISTS aliases (alias TEXT PRIMARY KEY, mid TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transitions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  mid TEXT NOT NULL, from_state TEXT, to_state TEXT NOT NULL, at REAL NOT NULL, by TEXT NOT NULL, evidence TEXT
);
CREATE INDEX IF NOT EXISTS transitions_mid ON transitions(mid);
"""


class LifecycleError(ValueError):
    pass


def db_path(data_dir):
    return os.path.join(str(data_dir), *DB)


def connect(data_dir):
    """The store for `data_dir` (created 0600 on first use), WAL, autocommit off."""
    p = db_path(data_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    new = not os.path.exists(p)
    conn = sqlite3.connect(p, timeout=10, isolation_level=None)
    if new:
        os.chmod(p, 0o600)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(_SCHEMA)
    return conn


def new_mid():
    return ID_PREFIX + secrets.token_hex(8)


def valid_mid(mid) -> bool:
    s = mid if isinstance(mid, str) else ""
    return (s.startswith(ID_PREFIX) and len(s) == len(ID_PREFIX) + 16
            and all(c in "0123456789abcdef" for c in s[len(ID_PREFIX):]))


def step_for_tool(tool):
    """The closed label for a tool call (unknown tools read as thinking: never the tool's own arguments)."""
    return _TOOL_STEP.get(str(tool or "").lower(), "thinking")


def _evidence(ev):
    if ev is None:
        return None
    if not isinstance(ev, dict):
        raise LifecycleError("evidence is a dict of ids")
    for k, v in ev.items():
        if not (isinstance(k, str) and _EVIDENCE_VALUE.match(k)):
            raise LifecycleError(f"evidence key {k!r} is not an id")
        if not (isinstance(v, (int, float)) or (isinstance(v, str) and _EVIDENCE_VALUE.match(v))):
            raise LifecycleError(f"evidence {k!r} is not an id (words never go here)")
    return json.dumps(ev, sort_keys=True)


def _log(conn, mid, frm, to, by, evidence, now):
    conn.execute("INSERT INTO transitions(mid, from_state, to_state, at, by, evidence) VALUES (?,?,?,?,?,?)",
                 (mid, frm, to, now, by, _evidence(evidence)))


def mid_for(data_dir, alias):
    """The mid an alias belongs to, or None."""
    with _conn(data_dir) as conn:
        r = conn.execute("SELECT mid FROM aliases WHERE alias = ?", (alias,)).fetchone()
        return r["mid"] if r else None


def mint(data_dir, seat_root, *, by, surface=None, actor=None, session=None, aliases=(), now=None):
    """The row for a person's message, minted once. If any alias already names a row, that row's mid comes back and
    the other aliases are linked to it (a held paste or a gateway-down mail after the gateway saw it): never two rows
    for one message. Returns (mid, created)."""
    now = time.time() if now is None else now
    aliases = [a for a in aliases if isinstance(a, str) and a]
    with _conn(data_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            known = None
            for a in aliases:
                r = conn.execute("SELECT mid FROM aliases WHERE alias = ?", (a,)).fetchone()
                if r:
                    known = r["mid"]
                    break
            if known:
                for a in aliases:
                    conn.execute("INSERT OR IGNORE INTO aliases(alias, mid) VALUES (?,?)", (a, known))
                conn.execute("COMMIT")
                return known, False
            mid = new_mid()
            conn.execute("INSERT INTO messages(mid, seat_root, surface, actor, session_at_delivery, state, received_at)"
                         " VALUES (?,?,?,?,?,?,?)", (mid, seat_root, surface, actor, session, "received", now))
            for a in aliases:
                conn.execute("INSERT OR IGNORE INTO aliases(alias, mid) VALUES (?,?)", (a, mid))
            _log(conn, mid, None, "received", by, {"session": session} if session else None, now)
            conn.execute("COMMIT")
            return mid, True
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def transition(data_dir, mid, to, *, by, evidence=None, last_step=None, acked_by=None, superseded_by=None,
               reason=None, now=None):
    """Move a row to `to` if NEXT allows it (a compare-and-set on the current state). Returns the state it left, or
    None when the move was not allowed (already terminal, or not a legal next state): nothing written then."""
    if to not in STATES:
        raise LifecycleError(f"unknown state {to!r}")
    if last_step is not None and last_step not in LAST_STEPS:
        raise LifecycleError(f"last_step must be one of LAST_STEPS, not {last_step!r}")
    if reason is not None and not _EVIDENCE_VALUE.match(str(reason)):
        raise LifecycleError("reason is a short tag, never words")
    now = time.time() if now is None else now
    stamp = {"read": "read_at", "acknowledged": "acked_at", "working": "working_at", "answered": "answered_at",
             "failed": "failed_at"}.get(to)
    with _conn(data_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            r = conn.execute("SELECT state FROM messages WHERE mid = ?", (mid,)).fetchone()
            if r is None or to not in NEXT.get(r["state"], set()):
                conn.execute("ROLLBACK")
                return None
            frm = r["state"]
            sets, args = ["state = ?"], [to]
            if stamp:
                sets.append(f"{stamp} = COALESCE({stamp}, ?)")
                args.append(now)
            for col, val in (("last_step", last_step), ("acked_by", acked_by), ("superseded_by", superseded_by),
                             ("reason", reason)):
                if val is not None:
                    sets.append(f"{col} = ?")
                    args.append(val)
            conn.execute(f"UPDATE messages SET {', '.join(sets)} WHERE mid = ? AND state = ?", (*args, mid, frm))
            _log(conn, mid, frm, to, by, evidence, now)
            conn.execute("COMMIT")
            return frm
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def spend_resume(data_dir, mid, attempt_id, *, by, now=None):
    """The one resume budget: resume_count 0 -> 1 naming `attempt_id`, committed BEFORE the voice speaks. True = this
    voice won and may send (it then logs the attempt with `note_sent`); False = another voice already spent it."""
    if not _EVIDENCE_VALUE.match(str(attempt_id)):
        raise LifecycleError("attempt_id is an id")
    now = time.time() if now is None else now
    with _conn(data_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("UPDATE messages SET resume_count = 1, attempt_id = ? WHERE mid = ? AND resume_count = 0",
                           (attempt_id, mid))
        won = cur.rowcount == 1
        if won:
            _log(conn, mid, None, "resume_spent", by, {"attempt": attempt_id}, now)
        conn.execute("COMMIT")
        return won


def note_sent(data_dir, mid, attempt_id, *, by, now=None):
    """The send-attempt log, written between the spend and the send (design r4 log order)."""
    now = time.time() if now is None else now
    with _conn(data_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("UPDATE messages SET resume_sent_at = ? WHERE mid = ? AND attempt_id = ? "
                           "AND resume_sent_at IS NULL", (now, mid, attempt_id))
        if cur.rowcount == 1:
            _log(conn, mid, None, "resume_sent", by, {"attempt": attempt_id}, now)
        conn.execute("COMMIT")
        return cur.rowcount == 1


def give_back(data_dir, mid, attempt_id, *, by, limit_fence_ok, now=None):
    """Return the budget once (design r5 F1): resume_count 1 -> 0 and giveback_count 0 -> 1 in one statement, only for
    the attempt that spent it. The CALLER proves the fence and passes `limit_fence_ok`: that attempt's turn ended on a
    limit row, the seat's limits.json row is the 5-hour window, its model matches the turn's, resets_at is ahead.
    Anything else leaves the count at 1. The attempt's sent mark is archived into the log, so a late attempt row can
    never look like "spent, nothing sent"."""
    if not limit_fence_ok:
        return False
    now = time.time() if now is None else now
    with _conn(data_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT resume_sent_at FROM messages WHERE mid = ? AND attempt_id = ?",
                         (mid, attempt_id)).fetchone()
        cur = conn.execute("UPDATE messages SET resume_count = 0, giveback_count = 1, attempt_id = NULL, "
                           "resume_sent_at = NULL WHERE mid = ? AND resume_count = 1 AND giveback_count = 0 "
                           "AND attempt_id = ?", (mid, attempt_id))
        ok = cur.rowcount == 1
        if ok:
            ev = {"attempt": attempt_id}
            if r and r["resume_sent_at"] is not None:
                ev["sent_at"] = round(r["resume_sent_at"], 3)
            _log(conn, mid, None, "resume_given_back", by, ev, now)
        conn.execute("COMMIT")
        return ok


def get(data_dir, mid):
    with _conn(data_dir) as conn:
        r = conn.execute("SELECT * FROM messages WHERE mid = ?", (mid,)).fetchone()
        return dict(r) if r else None


def open_rows(data_dir, seat_root=None):
    """Rows not yet in a terminal state, oldest first."""
    q = "SELECT * FROM messages WHERE state NOT IN ({})".format(",".join("?" * len(TERMINAL)))
    args = list(TERMINAL)
    if seat_root:
        q += " AND seat_root = ?"
        args.append(seat_root)
    with _conn(data_dir) as conn:
        return [dict(r) for r in conn.execute(q + " ORDER BY received_at", args)]


def history(data_dir, mid):
    with _conn(data_dir) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM transitions WHERE mid = ? ORDER BY id", (mid,))]


class _conn:
    """A short-lived connection per call (the supervisor, hooks and the gateway are separate processes)."""
    def __init__(self, data_dir):
        self.c = connect(data_dir)

    def __enter__(self):
        return self.c

    def __exit__(self, *exc):
        self.c.close()
        return False
