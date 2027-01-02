"""One correlated dispatch and return path into the register (ARTURO-V3 P0.4; R31, R32).

A hand-off is a dispatch ATTEMPT in obligations.db (accountability.dispatch): obligation id, revision, job id,
attempt id, recipient, the dispatch message id, its delivery receipt, the recipient's explicit accept or
reject, timestamps, the result pointer and the verification outcome. Every move is a guarded transition
(queued, dispatched, accepted, in_progress, blocked, delivered, verified, failed, cancelled, superseded,
rejected). The recipient answers by replying to the dispatch message itself (msg_store reply --message-id), so
intake and postcall read one return path and write one authoritative result. A row is handed only once its
dispatch message exists. A crash between persisting an attempt and sending it is reconciled against the
message bus before any resend; a stale or foreign reply never moves an attempt.

Fixtures only: a scratch register, a scratch message bus and test seat mailboxes. Names are fictional."""
import sqlite3
import sys

import pytest

from accountability import ledger

REPO = __import__("pathlib").Path(__file__).resolve().parents[3]
NOW = 1798790400  # 2027-01-01 05:00Z
SENDER = "postcall-dev"


def _scratch_bus(path):
    with sqlite3.connect(path) as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY, conversation_id TEXT, task_id TEXT, parent_id TEXT,
                type TEXT NOT NULL, from_agent TEXT NOT NULL, to_agent TEXT NOT NULL,
                subject TEXT, body TEXT, priority TEXT NOT NULL DEFAULT 'medium',
                source TEXT DEFAULT 'system', status TEXT NOT NULL DEFAULT 'pending',
                retry_count INTEGER NOT NULL DEFAULT 0, max_retries INTEGER NOT NULL DEFAULT 5,
                metadata TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')),
                attempted_at TEXT, delivered_at TEXT, acknowledged_at TEXT, archived_at TEXT, error TEXT);
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY, subject TEXT, participants TEXT, task_id TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')));""")
    sys.path.insert(0, str(REPO))
    from msg_store import MessageStore
    MessageStore(db_path=path).migrate()
    return MessageStore(db_path=path)


# Register schema "dispatch_attempt v1" (agreed with intake-dev, msg_28a60ecb / msg_e9d54b65). intake-dev's
# ledger.connect() migration creates it; until that lands these tests build it here, never in production code.
V1 = """
ALTER TABLE obligations ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS dispatch_attempt (
  attempt_id TEXT PRIMARY KEY, obligation_id TEXT NOT NULL, revision INTEGER NOT NULL, job_id TEXT,
  source TEXT NOT NULL, recipient TEXT NOT NULL, state TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0,
  msg_id TEXT, dispatched_at INTEGER, receipt_at INTEGER, due_sent TEXT, accepted_at INTEGER, accepted_by TEXT,
  rejected_at INTEGER, reason TEXT, result_ref TEXT, delivered_at INTEGER, verified_at INTEGER,
  verify_ok INTEGER, verify_evidence TEXT, reply_seen TEXT NOT NULL DEFAULT '[]',
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_live ON dispatch_attempt(obligation_id, revision)
  WHERE state IN ('queued','dispatched','accepted','in_progress','blocked','delivered','verified');
CREATE INDEX IF NOT EXISTS by_msg ON dispatch_attempt(msg_id);
"""


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    reg = str(tmp_path / "acct" / "obligations.db")
    bus = str(tmp_path / "bus" / "tasks.db")
    (tmp_path / "bus").mkdir()
    monkeypatch.setenv("ACCOUNTABILITY_DB", reg)
    monkeypatch.setenv("MSG_DB_PATH", bus)
    con = ledger.connect(reg)
    if "revision" not in [r[1] for r in con.execute("PRAGMA table_info(obligations)")]:
        con.executescript(V1)
    con.close()
    return {"reg": reg, "bus": bus, "store": _scratch_bus(bus)}


def _revise(dispatch, oid):
    """Stands in for intake-dev's ledger.revise(oid, why): bump the revision and end the live attempts."""
    con = ledger.connect()
    with con:
        n = con.execute("UPDATE obligations SET revision=revision+1 WHERE id=? RETURNING revision",
                        (oid,)).fetchone()[0]
        dispatch.end_live(con, oid, "superseded", f"revised:{n}:test")
    con.close()


@pytest.fixture
def dispatch():
    from accountability import dispatch as d          # the register interface under test (P0.4)
    return d


@pytest.fixture
def transport(env, dispatch):
    return dispatch.MsgStoreTransport(env["bus"], priority="low")   # low: no send-time delivery child


def _row(what="Dana gets the venue shortlist", ref="pocket:p04#a"):
    return ledger.record(person="Dana Reyes", what=what, direction="promised", source="postcall", source_ref=ref,
                         ts=NOW - 3600, now=NOW - 3600, similar=False, offer="want an agent to do it?",
                         owning_agent="seat-alpha")["id"]


def _reply(env, msg_id, body):
    """The recipient answers on the dispatch message itself (msg_store reply --message-id)."""
    return env["store"].reply(msg_id, body)


def _attempts(dispatch, oid):
    return dispatch.attempts(oid)


def _msgs(env):
    with sqlite3.connect(env["bus"]) as c:
        return c.execute("SELECT id, to_agent, subject FROM messages WHERE from_agent=? ORDER BY rowid",
                         (SENDER,)).fetchall()


# --- the transition table -------------------------------------------------------------------------------

def test_the_transition_table_is_closed_and_guarded(dispatch):
    t = dispatch.TRANSITIONS
    assert set(t) == {"queued", "dispatched", "accepted", "in_progress", "blocked", "delivered", "verified",
                      "failed", "cancelled", "superseded", "rejected"}
    assert t["queued"] >= {"dispatched", "cancelled", "superseded"} and "accepted" not in t["queued"]
    assert "delivered" not in t["dispatched"]                       # never a result before an explicit accept
    assert t["delivered"] == {"verified", "failed"}
    for final in ("verified", "failed", "cancelled", "superseded", "rejected"):
        assert t[final] == set()


def test_an_illegal_or_stale_move_is_refused(env, dispatch):
    oid = _row()
    a = dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW)
    with pytest.raises(dispatch.StaleTransition):
        dispatch.transition(a["attempt_id"], "accepted", expect=("queued",), seq=a["seq"], now=NOW)
    dispatch.transition(a["attempt_id"], "cancelled", expect=("queued",), seq=a["seq"], now=NOW)
    with pytest.raises(dispatch.StaleTransition):                    # the seq moved: a second writer lost
        dispatch.transition(a["attempt_id"], "dispatched", expect=("queued",), seq=a["seq"], now=NOW)
    assert _attempts(dispatch, oid)[0]["state"] == "cancelled"


def test_a_writer_holding_an_old_seq_loses_even_when_the_state_still_matches(env, dispatch, transport):
    oid = _row()
    dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW)
    dispatch.send_pending(transport, sender=SENDER, now=NOW)
    (a,) = _attempts(dispatch, oid)
    _reply(env, a["msg_id"], "accept")
    _reply(env, a["msg_id"], "progress")
    dispatch.collect(transport, sender=SENDER, now=NOW + 10)
    (a,) = _attempts(dispatch, oid)
    assert a["state"] == "in_progress"
    dispatch.transition(a["attempt_id"], "in_progress", expect=("in_progress",), seq=a["seq"], now=NOW + 20)
    with pytest.raises(dispatch.StaleTransition):                    # read the same row, wrote second
        dispatch.transition(a["attempt_id"], "blocked", expect=("in_progress",), seq=a["seq"], now=NOW + 20)
    assert _attempts(dispatch, oid)[0]["state"] == "in_progress"


# --- the transport -------------------------------------------------------------------------------------

def test_a_row_is_handed_only_once_its_dispatch_message_exists(env, dispatch, transport):
    oid = _row()
    dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW)
    assert ledger.get(oid)["status"] == "open"                       # queued is not handed
    dispatch.send_pending(transport, sender=SENDER, now=NOW)
    (a,) = _attempts(dispatch, oid)
    assert a["state"] == "dispatched" and a["msg_id"] == _msgs(env)[0][0]
    assert ledger.get(oid)["status"] == "handed"
    assert f"[dispatch {a['attempt_id']}]" in _msgs(env)[0][2]


def test_a_crash_between_persist_and_send_never_sends_twice(env, dispatch, transport, monkeypatch):
    oid = _row()
    dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW)
    real = transport.send

    def send_then_crash(*a, **kw):
        real(*a, **kw)
        raise SystemExit("crash after the message went out, before the register knew")
    monkeypatch.setattr(transport, "send", send_then_crash)
    with pytest.raises(SystemExit):
        dispatch.send_pending(transport, sender=SENDER, now=NOW)
    monkeypatch.setattr(transport, "send", real)
    dispatch.send_pending(transport, sender=SENDER, now=NOW + 60)    # reconciled against the bus first
    (a,) = _attempts(dispatch, oid)
    assert len(_msgs(env)) == 1 and a["state"] == "dispatched" and a["msg_id"] == _msgs(env)[0][0]


def test_a_crash_before_the_send_sends_once_on_recovery(env, dispatch, transport, monkeypatch):
    oid = _row()
    dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW)
    monkeypatch.setattr(transport, "send", lambda *a, **kw: (_ for _ in ()).throw(SystemExit("crash")))
    with pytest.raises(SystemExit):
        dispatch.send_pending(transport, sender=SENDER, now=NOW)
    monkeypatch.undo()
    monkeypatch.setenv("ACCOUNTABILITY_DB", env["reg"])
    monkeypatch.setenv("MSG_DB_PATH", env["bus"])
    dispatch.send_pending(dispatch.MsgStoreTransport(env["bus"], priority="low"), sender=SENDER, now=NOW + 60)
    assert len(_msgs(env)) == 1 and _attempts(dispatch, oid)[0]["state"] == "dispatched"


def test_the_receipt_is_the_bus_delivery_stamp(env, dispatch, transport):
    oid = _row()
    dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW)
    dispatch.send_pending(transport, sender=SENDER, now=NOW)
    (a,) = _attempts(dispatch, oid)
    dispatch.collect(transport, sender=SENDER, now=NOW + 30)
    assert _attempts(dispatch, oid)[0]["receipt_at"] is None         # not delivered yet: no receipt claimed
    env["store"].deliver(a["msg_id"])
    dispatch.collect(transport, sender=SENDER, now=NOW + 60)
    assert _attempts(dispatch, oid)[0]["receipt_at"] is not None


def test_accept_then_delivered_writes_one_authoritative_result(env, dispatch, transport):
    oid = _row()
    dispatch.queue(oid, recipient="seat-alpha", source="postcall", job_id="job_abc", now=NOW)
    dispatch.send_pending(transport, sender=SENDER, now=NOW)
    (a,) = _attempts(dispatch, oid)
    _reply(env, a["msg_id"], "accept")
    dispatch.collect(transport, sender=SENDER, now=NOW + 60)
    assert _attempts(dispatch, oid)[0]["state"] == "accepted" and _attempts(dispatch, oid)[0]["accepted_at"]
    _reply(env, a["msg_id"], "delivered https://example.invalid/shortlist")
    dispatch.collect(transport, sender=SENDER, now=NOW + 120)
    dispatch.collect(transport, sender=SENDER, now=NOW + 180)        # idempotent
    (a,) = _attempts(dispatch, oid)
    assert (a["state"], a["result_ref"], a["job_id"]) == ("delivered", "https://example.invalid/shortlist", "job_abc")
    row = ledger.get(oid)
    assert (row["status"], row["result_ref"]) == ("delivered", "https://example.invalid/shortlist")
    dispatch.verify(a["attempt_id"], ok=True, evidence="opened the link", now=NOW + 240)
    assert _attempts(dispatch, oid)[0]["state"] == "verified"


def test_a_reply_from_anyone_but_the_recipient_moves_nothing(env, dispatch, transport):
    oid = _row()
    dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW)
    dispatch.send_pending(transport, sender=SENDER, now=NOW)
    (a,) = _attempts(dispatch, oid)
    env["store"].send("seat-gamma", SENDER, "reply", subject="re", body="accept", parent_id=a["msg_id"],
                      priority="low", allow_unaddressable=True)
    dispatch.collect(transport, sender=SENDER, now=NOW + 60)
    assert _attempts(dispatch, oid)[0]["state"] == "dispatched"


def test_a_late_reply_to_a_superseded_revision_is_stale(env, dispatch, transport):
    oid = _row()
    dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW)
    dispatch.send_pending(transport, sender=SENDER, now=NOW)
    (old,) = _attempts(dispatch, oid)
    _revise(dispatch, oid)                                             # the ask was revised
    _reply(env, old["msg_id"], "delivered https://example.invalid/old")
    dispatch.collect(transport, sender=SENDER, now=NOW + 60)
    assert (_attempts(dispatch, oid)[0]["state"], _attempts(dispatch, oid)[0]["reason"]) == ("superseded", "revised:1:test")
    assert ledger.get(oid)["status"] != "delivered"


def test_a_row_closed_elsewhere_cancels_its_live_attempt_so_a_late_result_is_stale(env, dispatch, transport):
    oid = _row()
    dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW)
    dispatch.send_pending(transport, sender=SENDER, now=NOW)
    (a,) = _attempts(dispatch, oid)
    _reply(env, a["msg_id"], "accept")
    dispatch.collect(transport, sender=SENDER, now=NOW + 10)
    con = ledger.connect()
    with con:                                                          # intake-dev's mark_done hook, in-transaction
        assert dispatch.end_live(con, oid, "cancelled", "row_done") == 1
    con.close()
    _reply(env, a["msg_id"], "delivered https://example.invalid/late")
    dispatch.collect(transport, sender=SENDER, now=NOW + 20)
    (a,) = _attempts(dispatch, oid)
    assert (a["state"], a["reason"], a["result_ref"]) == ("cancelled", "row_done", None)
    assert ledger.get(oid)["result_ref"] is None


# --- the decisive test ------------------------------------------------------------------------------------

def test_crash_rejection_and_wrong_mailbox_leave_one_accepted_attempt_and_one_result(env, dispatch, transport,
                                                                                    monkeypatch):
    oid = _row()
    # 1. A crash after the message went out: reconciled, never re-sent.
    dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW)
    real = transport.send

    def send_then_crash(*a, **kw):
        real(*a, **kw)
        raise SystemExit("crash")
    monkeypatch.setattr(transport, "send", send_then_crash)
    with pytest.raises(SystemExit):
        dispatch.send_pending(transport, sender=SENDER, now=NOW)
    monkeypatch.setattr(transport, "send", real)
    dispatch.send_pending(transport, sender=SENDER, now=NOW + 10)
    (a1,) = _attempts(dispatch, oid)
    # 2. The recipient rejects it: a new attempt to another seat.
    _reply(env, a1["msg_id"], "reject: no capacity this week")
    dispatch.collect(transport, sender=SENDER, now=NOW + 20)
    a2 = dispatch.queue(oid, recipient="seat-beta", source="postcall", now=NOW + 30)
    # 3. The bus puts it in the wrong mailbox: that attempt fails, and its foreign "accept" is ignored.
    monkeypatch.setattr(transport, "route", {"seat-beta": "seat-gamma"})
    dispatch.send_pending(transport, sender=SENDER, now=NOW + 40)
    wrong = next(m for m in _msgs(env) if m[1] == "seat-gamma")
    _reply(env, wrong[0], "accept")
    dispatch.collect(transport, sender=SENDER, now=NOW + 50)
    monkeypatch.setattr(transport, "route", {})
    a3 = dispatch.queue(oid, recipient="seat-beta", source="postcall", now=NOW + 60)
    dispatch.send_pending(transport, sender=SENDER, now=NOW + 70)
    a3 = next(a for a in _attempts(dispatch, oid) if a["attempt_id"] == a3["attempt_id"])
    _reply(env, a3["msg_id"], "accept")
    _reply(env, a1["msg_id"], "accept")                               # a late change of mind on the rejected one
    dispatch.collect(transport, sender=SENDER, now=NOW + 80)
    _reply(env, a3["msg_id"], "delivered https://example.invalid/shortlist")
    dispatch.collect(transport, sender=SENDER, now=NOW + 90)

    states = {a["attempt_id"]: a["state"] for a in _attempts(dispatch, oid)}
    assert states == {a1["attempt_id"]: "rejected", a2["attempt_id"]: "failed", a3["attempt_id"]: "delivered"}
    assert [a["attempt_id"] for a in _attempts(dispatch, oid) if a["accepted_at"]] == [a3["attempt_id"]]
    assert next(a for a in _attempts(dispatch, oid) if a["attempt_id"] == a2["attempt_id"])["reason"] == \
        "wrong_mailbox"
    assert len([m for m in _msgs(env) if m[1] == "seat-alpha"]) == 1  # the crash never sent twice
    row = ledger.get(oid)
    assert (row["status"], row["result_ref"]) == ("delivered", "https://example.invalid/shortlist")
    assert dispatch.results(oid) == [{"attempt_id": a3["attempt_id"], "result_ref":
                                      "https://example.invalid/shortlist"}]


def test_only_one_attempt_per_revision_is_live_at_a_time(env, dispatch):
    oid = _row()
    a = dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW)
    assert dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW + 5)["attempt_id"] == a["attempt_id"]
    with pytest.raises(dispatch.StaleTransition):                     # another seat while one is live: refused
        dispatch.queue(oid, recipient="seat-beta", source="intake", now=NOW + 5)


def test_a_delivered_reply_never_lands_on_a_row_whose_revision_moved_without_the_hook(env, dispatch, transport):
    """Belt and braces: even if some writer bumps the revision without ending the attempt, the result is refused."""
    oid = _row()
    dispatch.queue(oid, recipient="seat-alpha", source="postcall", now=NOW)
    dispatch.send_pending(transport, sender=SENDER, now=NOW)
    (a,) = _attempts(dispatch, oid)
    _reply(env, a["msg_id"], "accept")
    dispatch.collect(transport, sender=SENDER, now=NOW + 10)
    con = ledger.connect()
    with con:
        con.execute("UPDATE obligations SET revision=revision+1 WHERE id=?", (oid,))
    con.close()
    _reply(env, a["msg_id"], "delivered https://example.invalid/old-ask")
    dispatch.collect(transport, sender=SENDER, now=NOW + 20)
    assert _attempts(dispatch, oid)[0]["state"] == "accepted"
    assert ledger.get(oid)["status"] == "handed" and ledger.get(oid)["result_ref"] is None
