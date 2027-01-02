"""Dispatch attempts: one correlated hand-off and return path into the register (ARTURO-V3 P0.4; R31, R32).

A hand-off of an obligation to a seat is an ATTEMPT row in obligations.db (table dispatch_attempt): obligation
id, revision (obligations.revision at queue time: ledger.revise bumps it), job id, attempt id, recipient, the dispatch message id, its
delivery receipt, the recipient's explicit accept or reject, the result pointer and the verification outcome,
with timestamps. Every move is a guarded transition (TRANSITIONS; state AND seq must still match), so a second
writer or a stale reply never overwrites a newer state.

The recipient answers on the dispatch message itself (msg_store reply --message-id <dispatch id>): one line
starting accept | reject[: why] | progress | blocked[: why] | delivered <pointer> | failed[: why]. collect()
reads those replies for every source, so intake and postcall share one return path and one result. Only the
recipient's replies count and each applies once; replies to a final or superseded attempt move nothing.

A row is handed once its dispatch message exists (never before), and delivered through ledger.mark_delivered
only while the attempt's revision is still the row's. A crash between queueing and sending is reconciled
against the message bus (the subject tag) before anything is sent again. Owner: intake-dev (the register);
callers write only through these functions."""
import hashlib
import json
import os
import sqlite3
import sys
import time
from typing import Any, Dict, List, Optional

from accountability import ledger

TRANSITIONS = {
    "queued": {"dispatched", "cancelled", "superseded"},
    "dispatched": {"accepted", "rejected", "failed", "cancelled", "superseded"},
    "accepted": {"in_progress", "blocked", "delivered", "failed", "cancelled", "superseded"},
    "in_progress": {"in_progress", "blocked", "delivered", "failed", "cancelled", "superseded"},
    "blocked": {"in_progress", "blocked", "delivered", "failed", "cancelled", "superseded"},
    "delivered": {"verified", "failed"},
    "verified": set(), "failed": set(), "cancelled": set(), "superseded": set(), "rejected": set(),
}
LIVE = ("queued", "dispatched", "accepted", "in_progress", "blocked", "delivered", "verified")
ACTIVE = ("dispatched", "accepted", "in_progress", "blocked")      # waiting on the recipient
WORKING = ("accepted", "in_progress", "blocked")

class StaleTransition(Exception):
    """The attempt is not in the state (or seq) the caller read, or the move is not in TRANSITIONS."""


def _connect(path: Optional[str] = None):
    """The register, with the dispatch_attempt v1 table and obligations.revision that ledger.connect() creates
    (intake-dev is the one migration writer; this module never creates or alters a table)."""
    return ledger.connect(path)


def _now(now) -> int:
    return int(now if now is not None else time.time())


def _get(con, attempt_id: str) -> Optional[Dict[str, Any]]:
    r = con.execute("SELECT * FROM dispatch_attempt WHERE attempt_id=?", (attempt_id,)).fetchone()
    return dict(r) if r else None


def attempts(oid: str, path: Optional[str] = None) -> List[Dict[str, Any]]:
    con = _connect(path)
    try:
        return [dict(r) for r in con.execute("SELECT * FROM dispatch_attempt WHERE obligation_id=?"
                                             " ORDER BY created_at, rowid", (oid,))]
    finally:
        con.close()


def results(oid: str, path: Optional[str] = None) -> List[Dict[str, Any]]:
    """The authoritative result(s) for a row: at most one per revision by the live-attempt index."""
    return [{"attempt_id": a["attempt_id"], "result_ref": a["result_ref"]} for a in attempts(oid, path)
            if a["state"] in ("delivered", "verified")]


def queue(oid: str, *, recipient: str, source: str, job_id: Optional[str] = None, now=None,
          path: Optional[str] = None) -> Dict[str, Any]:
    """Persist a hand-off before anything is sent. The live attempt for the row's current revision is returned
    as is when it goes to the same recipient; another recipient while one is live is refused."""
    t = _now(now)
    con = _connect(path)
    try:
        with con:
            row = con.execute("SELECT revision FROM obligations WHERE id=?", (oid,)).fetchone()
            if row is None:
                raise KeyError(f"no obligation {oid}")
            rev = row["revision"]
            marks = ",".join("?" * len(LIVE))
            live = con.execute(f"SELECT * FROM dispatch_attempt WHERE obligation_id=? AND revision=?"
                               f" AND state IN ({marks})", (oid, rev, *LIVE)).fetchone()
            if live is not None:
                if live["recipient"] == recipient:
                    return dict(live)
                raise StaleTransition(f"{oid} already has live attempt {live['attempt_id']} to {live['recipient']}")
            n = con.execute("SELECT COUNT(*) FROM dispatch_attempt WHERE obligation_id=? AND revision=?",
                            (oid, rev)).fetchone()[0]
            aid = "att_" + hashlib.sha1(f"{oid}|{rev}|{recipient}|{n + 1}".encode()).hexdigest()[:12]
            con.execute("INSERT INTO dispatch_attempt (attempt_id, obligation_id, revision, job_id, source,"
                        " recipient, state, created_at, updated_at) VALUES (?,?,?,?,?,?,'queued',?,?)",
                        (aid, oid, rev, job_id, source, recipient, t, t))
            return _get(con, aid)
    finally:
        con.close()


def transition(attempt_id: str, to: str, *, expect, seq: int, now=None, path: Optional[str] = None,
               **fields) -> Dict[str, Any]:
    """Move an attempt from one of `expect` to `to`, only if its seq is still `seq` (every move adds one)."""
    expect = tuple(expect)
    if any(to not in TRANSITIONS.get(s, set()) for s in expect):
        raise StaleTransition(f"{attempt_id}: {expect} -> {to} is not a transition")
    con = _connect(path)
    try:
        with con:
            return _move(con, attempt_id, to, expect, seq, _now(now), fields)
    finally:
        con.close()


def _move(con, attempt_id, to, expect, seq, t, fields):
    cols = {"state": to, "updated_at": t, **fields}
    marks = ",".join("?" * len(expect))
    n = con.execute(f"UPDATE dispatch_attempt SET {', '.join(f'{k}=?' for k in cols)}, seq=seq+1"
                    f" WHERE attempt_id=? AND state IN ({marks}) AND seq=?",
                    (*cols.values(), attempt_id, *expect, seq)).rowcount
    if n != 1:
        raise StaleTransition(f"{attempt_id}: not in {expect} at seq {seq}")
    return _get(con, attempt_id)


def _stamp(con, a, t, **fields):
    """Record facts without a state change (receipt, replies seen), under the same seq guard."""
    return _move(con, a["attempt_id"], a["state"], (a["state"],), a["seq"], t, fields)


def tag(attempt_id: str) -> str:
    return f"[dispatch {attempt_id}]"


def body(a: Dict[str, Any], row: Dict[str, Any]) -> str:
    return "\n".join([
        f"Obligation {a['obligation_id']} (attempt {a['attempt_id']}, revision {a['revision']}"
        + (f", job {a['job_id']}" if a.get("job_id") else "") + ").",
        f"Work: {row.get('what')}" + (f" · due {row['by_when']}" if row.get("by_when") else ""),
        "Answer on THIS message (msg_store.py reply --message-id <this message id> --body-file <file>), first line:",
        "  accept | reject: <why> | progress | blocked: <why> | delivered <path or link> | failed: <why>",
        "Accept or reject first; only an accepted attempt can deliver. Never send anything as Shaw."])


def send_pending(transport, *, sender: str, now=None, path: Optional[str] = None,
                 source: Optional[str] = None) -> List[str]:
    """Send every queued attempt (of `source`, if given). One already on the bus (a crash after the send) is
    recorded, never sent again. The row is handed once its message exists."""
    t = _now(now)
    con = _connect(path)
    try:
        queued = [dict(r) for r in con.execute(
            "SELECT * FROM dispatch_attempt WHERE state='queued'" + (" AND source=?" if source else "")
            + " ORDER BY created_at, rowid", (source,) if source else ())]
    finally:
        con.close()
    sent = []
    for a in queued:
        row = ledger.get(a["obligation_id"], path) or {}
        found = transport.find(sender, tag(a["attempt_id"]))
        msg_id = found["id"] if found else transport.send(
            sender, a["recipient"], f"{tag(a['attempt_id'])} {row.get('what') or ''}".strip(), body(a, row),
            {"attempt_id": a["attempt_id"], "obligation": a["obligation_id"]})
        con = _connect(path)
        try:
            with con:
                _move(con, a["attempt_id"], "dispatched", ("queued",), a["seq"], t,
                      {"msg_id": msg_id, "dispatched_at": t})
                con.execute("UPDATE obligations SET status='handed', owning_agent=?, updated_at=?"
                            " WHERE id=? AND status IN ('open','offered','declined')",
                            (a["recipient"], t, a["obligation_id"]))
        finally:
            con.close()
        sent.append(msg_id)
    return sent


def _verb(text: str):
    line = (text or "").strip().splitlines()[0].strip() if (text or "").strip() else ""
    word, _, rest = line.partition(" ")
    word = word.rstrip(":").lower()
    rest = rest.lstrip(": ").strip()
    if word in ("accept", "accepted"):
        return "accept", rest
    if word in ("reject", "rejected", "decline", "declined"):
        return "reject", rest
    if word in ("progress", "started", "working"):
        return "progress", rest
    if word == "blocked":
        return "blocked", rest
    if word == "delivered":
        return "delivered", rest
    if word == "failed":
        return "failed", rest
    return None, rest


def collect(transport, *, sender: str, now=None, path: Optional[str] = None) -> Dict[str, int]:
    """Read the bus for every attempt waiting on its recipient: the receipt, a wrong mailbox or undeliverable
    message, then the recipient's replies on the dispatch message, oldest first, each applied once."""
    t = _now(now)
    counts = {"moved": 0, "ignored": 0}
    con = _connect(path)
    try:
        marks = ",".join("?" * len(ACTIVE))
        waiting = [dict(r) for r in con.execute(f"SELECT * FROM dispatch_attempt WHERE state IN ({marks})"
                                                f" AND msg_id IS NOT NULL ORDER BY created_at, rowid", ACTIVE)]
    finally:
        con.close()
    for a in waiting:
        m = transport.get(a["msg_id"])
        if m is None:
            continue                    # unreadable right now: uncertain, never guessed
        con = _connect(path)
        try:
            with con:
                a = _get(con, a["attempt_id"])
                if a["state"] == "dispatched" and m["to_agent"] != a["recipient"]:
                    _move(con, a["attempt_id"], "failed", ("dispatched",), a["seq"], t, {"reason": "wrong_mailbox"})
                    counts["moved"] += 1
                    continue
                if a["state"] == "dispatched" and m.get("status") in ("failed", "dead_letter"):
                    _move(con, a["attempt_id"], "failed", ("dispatched",), a["seq"], t, {"reason": "undeliverable"})
                    counts["moved"] += 1
                    continue
                if m.get("delivered_at") and not a["receipt_at"]:
                    a = _stamp(con, a, t, receipt_at=t)
                seen = json.loads(a["reply_seen"] or "[]")
                for r in transport.replies(a["msg_id"]):
                    if r["id"] in seen:
                        continue
                    seen.append(r["id"])
                    a = _stamp(con, a, t, reply_seen=json.dumps(seen))
                    if r["from_agent"] != a["recipient"]:
                        counts["ignored"] += 1
                        continue
                    moved = _apply(con, a, r, t, path)
                    if moved is None:
                        counts["ignored"] += 1
                    else:
                        a = moved
                        counts["moved"] += 1
        finally:
            con.close()
    return counts


def _apply(con, a, reply, t, path):
    verb, rest = _verb(reply.get("body"))
    st = a["state"]
    if verb == "accept" and st == "dispatched":
        return _move(con, a["attempt_id"], "accepted", (st,), a["seq"], t, {"accepted_at": t,
                                                                           "accepted_by": reply["from_agent"]})
    if verb == "reject" and st == "dispatched":
        return _move(con, a["attempt_id"], "rejected", (st,), a["seq"], t, {"rejected_at": t, "reason": rest or None})
    if verb == "progress" and st in WORKING:
        return _move(con, a["attempt_id"], "in_progress", (st,), a["seq"], t, {})
    if verb == "blocked" and st in WORKING:
        return _move(con, a["attempt_id"], "blocked", (st,), a["seq"], t, {"reason": rest or None})
    if verb == "failed" and st in WORKING:
        return _move(con, a["attempt_id"], "failed", (st,), a["seq"], t, {"reason": rest or None})
    if verb == "delivered" and st in WORKING and rest:
        row = con.execute("SELECT revision FROM obligations WHERE id=?", (a["obligation_id"],)).fetchone()
        if row is None or row["revision"] != a["revision"]:
            return None                 # the ask was revised since: ledger.revise() superseded this attempt
        moved = _move(con, a["attempt_id"], "delivered", (st,), a["seq"], t, {"result_ref": rest, "delivered_at": t})
        con.execute("UPDATE obligations SET status='delivered', result_ref=?, updated_at=? WHERE id=?"
                    " AND status IN ('open','offered','declined','handed')", (rest, t, a["obligation_id"]))
        return moved
    return None


def end_live(con, oid: str, to: str, reason: str) -> int:
    """End every live attempt of a row inside the caller's open transaction on `con` (ledger.merge_in, mark_done,
    mark_dropped and revise call it): to 'superseded' or 'cancelled', with `reason` (merged_into:<oid>, row_done,
    row_dropped, revised:<n>). Their late replies are then stale. Returns how many ended."""
    if to not in ("superseded", "cancelled"):
        raise ValueError(to)
    t = int(time.time())
    n = 0
    for a in [dict(r) for r in con.execute(
            "SELECT * FROM dispatch_attempt WHERE obligation_id=? AND state IN"
            " ('queued','dispatched','accepted','in_progress','blocked')", (oid,))]:
        _move(con, a["attempt_id"], to, (a["state"],), a["seq"], t, {"reason": reason})
        n += 1
    return n


def verify(attempt_id: str, *, ok: bool, evidence: str, now=None, path: Optional[str] = None) -> Dict[str, Any]:
    """The verifier's outcome on a delivered attempt (a delivery receipt is not a verified result)."""
    con = _connect(path)
    try:
        a = _get(con, attempt_id)
    finally:
        con.close()
    if a is None:
        raise KeyError(attempt_id)
    t = _now(now)
    return transition(attempt_id, "verified" if ok else "failed", expect=("delivered",), seq=a["seq"], now=t,
                      path=path, verified_at=t, verify_ok=int(bool(ok)), verify_evidence=evidence)


class MsgStoreTransport:
    """The message bus as a dispatch transport: send, find by subject tag, read a message, read its replies
    (parent_id = the dispatch message). `route` maps a recipient to another mailbox (tests: a wrong mailbox)."""

    def __init__(self, db_path: Optional[str] = None, priority: str = "medium"):
        self.db_path = db_path or os.environ.get("MSG_DB_PATH") or os.path.expanduser("~/.orchestra/state/tasks.db")
        self.priority = priority
        self.route: Dict[str, str] = {}

    def _store(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        if root not in sys.path:
            sys.path.insert(0, root)
        from msg_store import MessageStore
        return MessageStore(db_path=self.db_path)

    def _ro(self):
        con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=30)
        con.row_factory = sqlite3.Row
        return con

    def send(self, sender, recipient, subject, body, metadata):
        return self._store().send(sender, self.route.get(recipient, recipient), "task", subject=subject, body=body,
                                  priority=self.priority, metadata=metadata)

    def find(self, sender, tag_text):
        con = self._ro()
        try:
            r = con.execute("SELECT id, to_agent, status, delivered_at FROM messages WHERE from_agent=?"
                            " AND instr(subject, ?) > 0 ORDER BY rowid LIMIT 1", (sender, tag_text)).fetchone()
            return dict(r) if r else None
        finally:
            con.close()

    def get(self, msg_id):
        con = self._ro()
        try:
            r = con.execute("SELECT id, to_agent, status, delivered_at FROM messages WHERE id=?",
                            (msg_id,)).fetchone()
            return dict(r) if r else None
        finally:
            con.close()

    def replies(self, msg_id):
        con = self._ro()
        try:
            return [dict(r) for r in con.execute("SELECT id, from_agent, body, created_at FROM messages"
                                                 " WHERE parent_id=? ORDER BY created_at, rowid", (msg_id,))]
        finally:
            con.close()
