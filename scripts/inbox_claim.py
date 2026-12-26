#!/usr/bin/env python3
"""inbox_claim.py: one worker per inbox, and no reply from a stale view.

Contract: friday-inbox-claim rev 7 (DEC-1798267908927102). Opt-in: nothing calls this unless a seat switches
its mail-watch to it (claim -> read the batch -> send --claim -> ack --claim, renew during long turns).

    inbox_claim.py claim   --agent A --worker W [--sender B] [--ttl 600]
    inbox_claim.py renew   --agent A --claim TOKEN [--ttl 600]
    inbox_claim.py ack     --claim TOKEN [--agent A] [--message-id X]
    inbox_claim.py release --agent A --claim TOKEN
    inbox_claim.py send    --from A --to B --claim TOKEN [msg_store send flags, --parent-id, --conversation-id]
    inbox_claim.py reply   -> exit 2 (use send --claim with --parent-id)

JSON on stdout. Exit 0 ok (a claim that finds the inbox held answers {"busy": true} with exit 0), 1 bus locked
on renew/ack/release/send, 2 usage, 3 refused (nothing written).

WHY ROWIDS. Both msg_store copies stamp created_at BEFORE taking the write lock, so a row can carry a time
before a claim and still commit after it. Every "newer than" decision here compares messages.rowid read
inside an IMMEDIATE txn (committed rows only; no code deletes from messages). Times are display only and are
written in msg_store's _now() format.

THE LEASE (table inbox_leases, created only here). One row per opted-in agent: who holds it (worker, token,
expires_at), floor_rowid (MAX(rowid) when this token took it), the open batch (msg ids, one sender, oldest
first), seen_json ({sender: highest rowid SHOWN to this token, batch + read_only}) and replied_id (the
send --claim that already went out for the open batch). A reply to sender B is refused while B has newer
mail than the worker was shown, or, for a sender the worker was never shown, while B has unacknowledged mail
or mail newer than the floor.

Never logs a message body; never prints the token except to the claimer it belongs to.
"""
import argparse
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
import msg_store as _ms  # noqa: E402

CAP = 20                 # actionable rows newly handed out per response
THREAD_CAP = 50
EMPTY_HOLD_S = 60        # an empty-inbox lease is held at most this long
DEFAULT_TTL = 600
DEFAULT_BUSY_MS = 30000  # msg_store's busy_timeout; INBOX_CLAIM_BUSY_MS / busy_ms= shorten it (tests)

ACTIONABLE = "status IN ('pending','delivered') AND (type IS NULL OR type != 'held_message')"
NOT_GONE = "status NOT IN ('retracted','expired')"
UNACKED = "status IN ('pending','processing','delivered')"
PRIORITY_ORDER = ("CASE priority WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 "
                  "WHEN 'low' THEN 3 ELSE 4 END")
COLS = "rowid AS rowid, *"

# No migration path: this table exists nowhere live yet (nothing calls inbox_claim before rollout), so a column
# added before rollout goes straight into the CREATE.
LEASE_DDL = """CREATE TABLE IF NOT EXISTS inbox_leases(
    agent TEXT PRIMARY KEY, worker TEXT NOT NULL, token TEXT NOT NULL,
    acquired_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    floor_rowid INTEGER NOT NULL,           -- MAX(rowid) when THIS token took the lease
    batch_json TEXT,                        -- the open batch: [msg ids], oldest first, one sender
    batch_base_rowid INTEGER,               -- min(batch rowid)-1 when the batch was BUILT; kept through acks
                                            -- and takeovers, cleared when the batch empties
    seen_json TEXT NOT NULL DEFAULT '{}',   -- {sender: highest rowid SHOWN to this token (batch + read_only)}
    replied_id TEXT)"""

# The stale-view guard's two questions (contract section 5).
GUARD_SEEN_SQL = ("SELECT id FROM messages WHERE from_agent=? AND to_agent=? AND rowid > ? AND "
                  + NOT_GONE + " ORDER BY rowid")
GUARD_UNSEEN_SQL = ("SELECT id FROM messages WHERE from_agent=? AND to_agent=? AND (" + UNACKED
                    + " OR rowid > ?) AND " + NOT_GONE + " ORDER BY rowid")

LOST = "lease lost: claim again"


class Refused(Exception):
    """Refused, nothing written. CLI: the payload as JSON, exit 3."""
    exit_code = 3

    def __init__(self, payload):
        super().__init__(payload.get("error") or payload.get("reason"))
        self.payload = payload


class _NoWrite(Exception):
    def __init__(self, out):
        super().__init__("no write")
        self.out = out


class _GuardRefusal(Exception):
    def __init__(self, reason, blocking, to=None):
        super().__init__(reason)
        self.reason, self.blocking, self.to = reason, blocking, to


def _utcnow():
    return datetime.now(tz=timezone.utc)


def _fmt(dt):
    return dt.isoformat()        # msg_store._now()'s format


def _parse(s):
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _live(row, now):
    return row is not None and _parse(row["expires_at"]) > now


def _db_path(db_path=None):
    # msg_store's own resolution (explicit > MSG_DB_PATH > DB_PATH) and its live-bus fence under pytest.
    return _ms.MessageStore(db_path=db_path).db_path


def _busy_ms(busy_ms):
    if busy_ms is not None:
        return int(busy_ms)
    try:
        return int(os.environ.get("INBOX_CLAIM_BUSY_MS") or DEFAULT_BUSY_MS)
    except ValueError:
        return DEFAULT_BUSY_MS


def _connect(path, busy_ms):
    conn = sqlite3.connect(path, timeout=busy_ms / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _is_locked(e):
    m = str(e).lower()
    return "locked" in m or "busy" in m


def _pause():
    """Test-only: a pause between reading and writing the lease (INBOX_CLAIM_TEST_PAUSE_MS). Inside the one
    IMMEDIATE txn it only slows a claim; it exists so the race test can prove the read and the write are
    never in separate transactions."""
    ms = os.environ.get("INBOX_CLAIM_TEST_PAUSE_MS")
    if ms:
        time.sleep(int(ms) / 1000.0)


def _run(db_path, busy_ms, fn):
    """fn(conn) inside ONE `BEGIN IMMEDIATE` txn (the first statement). Lock timeout -> busy JSON after ROLLBACK;
    Refused / _NoWrite -> ROLLBACK, nothing written."""
    path = _db_path(db_path)
    conn = None
    try:
        conn = _connect(path, _busy_ms(busy_ms))
        conn.execute("BEGIN IMMEDIATE")
        out = fn(conn)
        conn.execute("COMMIT")
        return out
    except _NoWrite as e:
        _rollback(conn)
        return e.out
    except sqlite3.OperationalError as e:
        _rollback(conn)
        if _is_locked(e):
            return {"busy": True, "reason": "bus locked"}
        raise
    except BaseException:
        _rollback(conn)
        raise
    finally:
        if conn is not None:
            conn.close()


def _rollback(conn):
    if conn is not None and conn.in_transaction:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass


def _rows(conn, sql, args=()):
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _actionable(r):
    return r["status"] in ("pending", "delivered") and r["type"] != "held_message"


def _inbox_order(conn, agent):
    """Actionable rows to `agent` in inbox() order (priority, then created_at)."""
    return _rows(conn, f"SELECT {COLS} FROM messages WHERE to_agent=? AND {ACTIONABLE} "
                       f"ORDER BY {PRIORITY_ORDER}, created_at ASC, rowid ASC", (agent,))


def _collect(conn, agent, sender, base, exclude=(), every_actionable=False, unseen=False):
    """(actionable rows, read_only rows, more) from `sender`, in rowid order.

    New batch: every actionable row (any rowid). Grow: actionable rows past `base` not already in the batch.
    read_only: every other row past `base` that the guard would count (any status but retracted/expired);
    for a sender this token was never shown (`unseen`), ALSO its unacknowledged rows at or below `base`
    (processing, held_message), which the unseen-sender guard counts too, so none stops blocking unshown.
    At most CAP actionable rows; when the cap is hit read_only stops at the same rowid, and the rest stay
    unseen (they keep blocking until a later claim returns them)."""
    sql = f"SELECT {COLS} FROM messages WHERE to_agent=? AND from_agent=? AND {ACTIONABLE}"
    args = [agent, sender]
    if not every_actionable:
        sql += " AND rowid > ?"
        args.append(base)
    acts = [r for r in _rows(conn, sql + " ORDER BY rowid", args) if r["id"] not in exclude]
    ro_where = f"(rowid > ? OR {UNACKED})" if unseen else "rowid > ?"  # unseen: unacked rows below the base too
    ro = _rows(conn, f"SELECT {COLS} FROM messages WHERE to_agent=? AND from_agent=? AND {ro_where} "
                     f"AND {NOT_GONE} AND NOT ({ACTIONABLE}) ORDER BY rowid", (agent, sender, base))
    more = 0
    if len(acts) > CAP:
        more = len(acts) - CAP
        acts = acts[:CAP]
        ro = [r for r in ro if r["rowid"] <= acts[-1]["rowid"]]
    return acts, ro, more


def _lease_row(conn, agent):
    return conn.execute("SELECT * FROM inbox_leases WHERE agent=?", (agent,)).fetchone()


# ------------------------------------------------------------------------------------------- claim

def claim(agent, worker, sender=None, ttl=DEFAULT_TTL, db_path=None, busy_ms=None):
    return _run(db_path, busy_ms, lambda conn: _claim_txn(conn, agent, worker, sender, int(ttl)))


def _claim_txn(conn, agent, worker, sender, ttl):
    conn.execute(LEASE_DDL)
    now = _utcnow()
    row = _lease_row(conn, agent)
    _pause()  # between the lease read and the lease write: one txn
    live = _live(row, now)
    if live and row["worker"] != worker:
        raise _NoWrite({"busy": True, "holder": row["worker"], "expires_at": row["expires_at"]})
    if live:                                   # same worker: keep token, seen, floor
        token, acquired, floor = row["token"], row["acquired_at"], row["floor_rowid"]
        seen = json.loads(row["seen_json"] or "{}")
    else:                                      # TAKE: never inherit what another worker SAW
        token, acquired = secrets.token_hex(16), _fmt(now)
        floor = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM messages").fetchone()[0]
        seen = {}
    open_ids = json.loads(row["batch_json"]) if row is not None and row["batch_json"] else []
    replied_id = row["replied_id"] if row is not None else None
    batch_base = row["batch_base_rowid"] if open_ids else None

    previous, batch, read_only, more = [], [], [], 0
    resumed = grew = sender_ignored = False
    if open_ids:
        got = {r["id"]: r for r in _rows(
            conn, f"SELECT {COLS} FROM messages WHERE id IN ({','.join('?' * len(open_ids))})", open_ids)}
        for mid in open_ids:
            r = got.get(mid)
            if r is not None and r["to_agent"] == agent and _actionable(r):
                batch.append(r)
            else:
                previous.append({"msg_id": mid, "status": r["status"] if r is not None else "missing"})
    if batch:                                  # RESUME the open batch
        S = batch[0]["from_agent"]
        oldest_open = min(r["rowid"] for r in batch) - 1
        takeover_base = batch_base if batch_base is not None else oldest_open  # where the batch BEGAN
        base = seen.get(S, takeover_base)    # unseen (takeover): the whole batch span, despite partial acks
        grown, read_only, more = _collect(conn, agent, S, base, exclude={r["id"] for r in batch},
                                          unseen=S not in seen)
        batch = batch + grown
        resumed, grew = True, bool(grown)
        sender_ignored = sender is not None and sender != S
        if batch_base is None:
            batch_base = oldest_open
    else:                                      # NEW batch
        replied_id = None
        S = sender
        if S is None:
            first = _inbox_order(conn, agent)
            S = first[0]["from_agent"] if first else None
        if S is not None:
            base = seen.get(S, floor)
            batch, read_only, more = _collect(conn, agent, S, base, every_actionable=True, unseen=S not in seen)
        batch_base = min(r["rowid"] for r in batch) - 1 if batch else None

    if S is not None:                          # the SEEN rule: the highest rowid shown in this response
        mark = max([r["rowid"] for r in batch + read_only], default=None)
        if mark is None:
            mark = seen.get(S, floor)
        seen[S] = max(mark, seen.get(S, mark))

    hold = min(ttl, EMPTY_HOLD_S) if (not batch and sender is None) else ttl
    expires_at = _fmt(now + timedelta(seconds=hold))
    batch_ids = [r["id"] for r in batch]
    conn.execute(
        "INSERT OR REPLACE INTO inbox_leases (agent, worker, token, acquired_at, expires_at, floor_rowid,"
        " batch_json, batch_base_rowid, seen_json, replied_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (agent, worker, token, acquired, expires_at, floor, json.dumps(batch_ids) if batch_ids else None,
         batch_base if batch_ids else None, json.dumps(seen, sort_keys=True), replied_id))

    replied_since, thread = [], []
    if batch:
        replied_since = _rows(conn, "SELECT rowid AS rowid, id, subject, body, created_at FROM messages "
                                    "WHERE from_agent=? AND to_agent=? AND rowid > ? ORDER BY rowid",
                              (agent, S, batch_base))
        convs = sorted({r["conversation_id"] for r in batch if r["conversation_id"]})
        if convs:
            thread = _rows(conn, f"SELECT {COLS} FROM messages WHERE conversation_id IN "
                                 f"({','.join('?' * len(convs))}) ORDER BY rowid LIMIT {THREAD_CAP}", convs)
    others = [{"from_agent": r["from_agent"], "count": r["n"]} for r in _rows(
        conn, f"SELECT from_agent, count(*) AS n FROM messages WHERE to_agent=? AND {ACTIONABLE} "
              f"AND from_agent != ? GROUP BY from_agent ORDER BY from_agent", (agent, S or ""))]
    return {"token": token, "agent": agent, "worker": worker, "expires_at": expires_at, "sender": S,
            "batch": batch, "read_only": read_only, "replied_since": replied_since, "resumed": resumed,
            "grew": grew, "replied_id": replied_id, "previous": previous, "more": more,
            "sender_ignored": sender_ignored,
            "pending_from_others": others, "thread": thread}


# ------------------------------------------------------------------------------------------- renew

def renew(agent, token, ttl=DEFAULT_TTL, db_path=None, busy_ms=None):
    def fn(conn):
        conn.execute(LEASE_DDL)
        now = _utcnow()
        row = _lease_row(conn, agent)
        if row is None or row["token"] != token or not _live(row, now):  # token check (renew)
            raise Refused({"error": LOST})
        exp = _fmt(now + timedelta(seconds=int(ttl)))
        conn.execute("UPDATE inbox_leases SET expires_at=? WHERE agent=?", (exp, agent))
        return {"renewed": True, "expires_at": exp}
    return _run(db_path, busy_ms, fn)


# --------------------------------------------------------------------------------------------- ack

def ack(token, message_id=None, agent=None, db_path=None, busy_ms=None):
    def fn(conn):
        conn.execute(LEASE_DDL)
        now = _utcnow()
        if agent is not None:
            row = _lease_row(conn, agent)
        else:
            row = conn.execute("SELECT * FROM inbox_leases WHERE token=?", (token,)).fetchone()
        if row is None or row["token"] != token or not _live(row, now):  # token check (ack)
            raise Refused({"error": LOST})
        open_ids = json.loads(row["batch_json"]) if row["batch_json"] else []
        want = [message_id] if message_id else list(open_ids)
        if not want:
            raise Refused({"error": "no open batch to ack"})
        outside = [m for m in want if m not in open_ids]
        if outside:
            raise Refused({"error": "not in the batch: ack only what claim handed you", "message_ids": outside})
        who = row["agent"]
        qs = ",".join("?" * len(want))
        before = {r["id"]: r for r in _rows(conn, f"SELECT id, to_agent, status FROM messages WHERE id IN ({qs})",
                                            want)}
        conn.execute(f"UPDATE messages SET status='acknowledged', acknowledged_at=? WHERE id IN ({qs}) "
                     f"AND to_agent=? AND status IN ('pending','delivered')", [_fmt(now)] + want + [who])
        acked, not_acked = [], []
        for m in want:
            r = before.get(m)
            if r is not None and r["to_agent"] == who and r["status"] in ("pending", "delivered"):
                acked.append(m)
            else:
                not_acked.append({"msg_id": m, "status": r["status"] if r is not None else "missing"})
        left = [m for m in open_ids if m not in want]
        if left:
            conn.execute("UPDATE inbox_leases SET batch_json=? WHERE agent=?", (json.dumps(left), who))
        else:
            conn.execute("UPDATE inbox_leases SET batch_json=NULL, batch_base_rowid=NULL, replied_id=NULL "
                         "WHERE agent=?", (who,))
        return {"acknowledged": acked, "not_acknowledged": not_acked, "batch": left}
    return _run(db_path, busy_ms, fn)


# ----------------------------------------------------------------------------------------- release

def release(agent, token, db_path=None, busy_ms=None):
    """Frees the lease the way expiry does: the open batch and replied_id stay for the next claim (the rows
    are still owed); the token is dead from here on."""
    def fn(conn):
        conn.execute(LEASE_DDL)
        row = _lease_row(conn, agent)
        if row is None or row["token"] != token:
            raise Refused({"error": "wrong token: the lease is not yours to release"})
        conn.execute("UPDATE inbox_leases SET expires_at=? WHERE agent=?", (_fmt(_utcnow()), agent))
        return {"released": True}
    return _run(db_path, busy_ms, fn)


# -------------------------------------------------------------------------------------------- send

def refusal_log_path(db_path):
    """<data dir behind the db path>/logs/msg-claim-refusals.jsonl: a scratch DB logs beside itself."""
    p = Path(os.path.abspath(db_path))
    data = p.parent.parent if p.parent.name == "state" else p.parent
    return data / "logs" / "msg-claim-refusals.jsonl"


def _log_refusal(db_path, frm, to, token, reason, blocking, body):
    b = (body or "").encode("utf-8")
    line = {"ts": _ms._now(), "from": frm, "to": to, "token": (token or "")[:8], "reason": reason,
            "blocking": blocking, "body_sha256": hashlib.sha256(b).hexdigest(), "body_len": len(body or "")}
    try:
        p = refusal_log_path(db_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, sort_keys=True) + "\n")
        return None
    except OSError as e:
        return str(e)


def _guard(from_agent, caller_to, token, msg_id):
    def g(conn, resolved_to):
        to_agent = resolved_to  # msg_store resolved the name: judge the seat id the row will carry
        conn.execute(LEASE_DDL)
        row = _lease_row(conn, from_agent)
        if row is None:
            raise _GuardRefusal("claim first: no inbox lease", [], to_agent)
        if row["token"] != token or not _live(row, _utcnow()):
            raise _GuardRefusal(LOST, [], to_agent)
        seen = json.loads(row["seen_json"] or "{}")
        if to_agent in seen:
            mark = seen[to_agent]  # this sender's own mark
            blocking = [r[0] for r in conn.execute(GUARD_SEEN_SQL, (to_agent, from_agent, mark))]
            if blocking:
                raise _GuardRefusal(f"thread moved, re-read: newer mail from {to_agent}", blocking, to_agent)
        else:
            blocking = [r[0] for r in conn.execute(GUARD_UNSEEN_SQL, (to_agent, from_agent, row["floor_rowid"]))]
            if blocking:
                raise _GuardRefusal(f"mail from {to_agent} you have not read: claim --sender {to_agent} first",
                                    blocking, to_agent)
        # replied_id only for a reply to the open batch's sender (BUILD-NOTES 8): a note to another seat
        # must not suppress the reply still owed after a takeover.
        open_ids = json.loads(row["batch_json"]) if row["batch_json"] else []
        owner = (conn.execute("SELECT from_agent FROM messages WHERE id=?", (open_ids[0],)).fetchone()
                 if open_ids else None)
        if owner is not None and owner[0] == to_agent:  # replied_id: batch sender only
            conn.execute("UPDATE inbox_leases SET replied_id=? WHERE agent=?", (msg_id, from_agent))
    return g


def send(from_agent, to_agent, token, subject="", body="", db_path=None, msg_type="task_request",
         priority="medium", parent_id=None, conversation_id=None, task_id=None, source="cli",
         closes_thread=False, reason=None, contributes_to=None, tenant_id=None):
    store = _ms.MessageStore(db_path=db_path)
    if parent_id and not conversation_id:
        parent = store.get(parent_id)
        conversation_id = (parent or {}).get("conversation_id")
    msg_id = _ms._gen_id()

    def refusal(reason_, blocking, **extra):
        out = {"sent": False, "refused": True, "reason": reason_, "blocking": blocking, "from": from_agent,
               "to": to_agent, "subject": subject, "body": body}
        out.update(extra)
        return out
    try:
        store.send(from_agent=from_agent, to_agent=to_agent, type=msg_type, subject=subject, body=body,
                   priority=priority, task_id=task_id, conversation_id=conversation_id, parent_id=parent_id,
                   source=source, msg_id=msg_id, closes_thread=closes_thread, reason=reason,
                   contributes_to=contributes_to, tenant_id=tenant_id,
                   pre_insert_guard=_guard(from_agent, to_agent, token, msg_id))
    except _GuardRefusal as e:
        to = e.to or to_agent
        err = _log_refusal(store.db_path, from_agent, to, token, e.reason, e.blocking, body)
        extra = {"log_error": err} if err else {}
        if to != to_agent:
            extra["addressed_as"] = to_agent
        out = refusal(e.reason, e.blocking, **extra)
        out["to"] = to
        raise Refused(out) from None
    except sqlite3.OperationalError as e:
        if not _is_locked(e):
            raise
        out = refusal("bus locked", [], busy=True)
        out.pop("refused")
        exc = Refused(out)
        exc.exit_code = 1
        raise exc from None
    out = {"sent": True, "id": msg_id}
    if getattr(store, "last_send_note", None):
        out["note"] = store.last_send_note
    return out


# --------------------------------------------------------------------------------------------- CLI

def _parser():
    p = argparse.ArgumentParser(prog="inbox_claim.py", description=__doc__.split("\n")[0])
    p.add_argument("--db", default=None, help="tasks.db (default: msg_store's MSG_DB_PATH / data dir)")
    sub = p.add_subparsers(dest="command")

    c = sub.add_parser("claim")
    c.add_argument("--agent", required=True)
    c.add_argument("--worker", required=True)
    c.add_argument("--sender", default=None)
    c.add_argument("--ttl", type=int, default=DEFAULT_TTL)

    c = sub.add_parser("renew")
    c.add_argument("--agent", required=True)
    c.add_argument("--claim", dest="token", required=True)
    c.add_argument("--ttl", type=int, default=DEFAULT_TTL)

    c = sub.add_parser("ack")
    c.add_argument("--claim", dest="token", required=True)
    c.add_argument("--agent", default=None)
    c.add_argument("--message-id", "--id", dest="message_id", default=None)

    c = sub.add_parser("release")
    c.add_argument("--agent", required=True)
    c.add_argument("--claim", dest="token", required=True)

    c = sub.add_parser("send")
    c.add_argument("--from", dest="from_agent", required=True)
    c.add_argument("--to", dest="to_agent", required=True)
    c.add_argument("--claim", dest="token", required=True)
    c.add_argument("--type", default="task_request")
    c.add_argument("--subject", default="")
    c.add_argument("--subject-file", default=None)
    c.add_argument("--body", default="")
    c.add_argument("--body-file", default=None)
    c.add_argument("--priority", default="medium")
    c.add_argument("--task-id", default=None)
    c.add_argument("--parent-id", default=None)
    c.add_argument("--conversation-id", default=None)
    c.add_argument("--source", default="cli")
    c.add_argument("--closes-thread", action="store_true", default=False)
    c.add_argument("--reason", default=None)
    c.add_argument("--contributes-to", dest="contributes_to", default=None)
    c.add_argument("--tenant", default=None)

    sub.add_parser("reply", add_help=False)
    return p


def _emit(obj):
    print(json.dumps(obj, default=str))


def _from_file(path, inline, flag):
    if inline:
        _emit({"sent": False, "error": f"--{flag} and --{flag}-file are mutually exclusive"})
        raise SystemExit(2)
    try:
        return Path(path).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        _emit({"sent": False, "error": f"--{flag}-file {path!r} unreadable: {e}. NOTHING WAS SENT."})
        raise SystemExit(2)


def main(argv=None):
    parser = _parser()
    args, unknown = parser.parse_known_args(sys.argv[1:] if argv is None else argv)
    if args.command == "reply":
        # msg_store's reply ignores --from, so it cannot carry the guard.
        _emit({"error": "use send --claim with --parent-id"})
        return 2
    if unknown:
        parser.print_usage(sys.stderr)
        _emit({"error": f"unrecognized arguments: {' '.join(unknown)}"})
        return 2
    if args.command is None:
        parser.print_usage(sys.stderr)
        return 2
    try:
        if args.command == "claim":
            _emit(claim(args.agent, args.worker, sender=args.sender, ttl=args.ttl, db_path=args.db))
            return 0
        if args.command == "renew":
            out = renew(args.agent, args.token, ttl=args.ttl, db_path=args.db)
        elif args.command == "ack":
            out = ack(args.token, message_id=args.message_id, agent=args.agent, db_path=args.db)
        elif args.command == "release":
            out = release(args.agent, args.token, db_path=args.db)
        else:
            body, subject = args.body, args.subject
            if args.body_file is not None:
                body = _from_file(args.body_file, args.body, "body")
            if args.subject_file is not None:
                subject = _from_file(args.subject_file, args.subject, "subject")
            try:
                out = send(args.from_agent, args.to_agent, args.token, subject=subject, body=body,
                           db_path=args.db, msg_type=args.type, priority=args.priority,
                           parent_id=args.parent_id, conversation_id=args.conversation_id,
                           task_id=args.task_id, source=args.source, closes_thread=args.closes_thread,
                           reason=args.reason, contributes_to=args.contributes_to, tenant_id=args.tenant)
            except Refused:
                raise
            except _ms.UnknownRecipient as e:
                _emit({"sent": False, "error": str(e), "subject": subject, "body": body})
                return 2
            except (_ms.ImpersonatedSender, _ms.SelfAddressedRow, _ms.UnaddressableTarget) as e:
                _emit({"sent": False, "error": str(e), "subject": subject, "body": body})
                return 1
    except Refused as e:
        _emit(e.payload)
        return e.exit_code
    _emit(out)
    return 1 if out.get("busy") else 0


if __name__ == "__main__":
    sys.exit(main())
