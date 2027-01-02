"""dispatch_attempt v1, the register side (ARTURO-V3 P0.4; intake-dev owns the schema, postcall-dev's dispatch.py
owns the rows): the table and the obligations.revision counter, ledger.revise(), and the hooks that end a row's
live hand-off when the row is merged, closed or revised. Names come from fictional_names.txt."""
import sqlite3
import sys
import types

import pytest

from accountability import ledger

NOW = 1798905600
V1_COLUMNS = ["attempt_id", "obligation_id", "revision", "job_id", "source", "recipient", "state", "seq", "msg_id",
              "dispatched_at", "receipt_at", "due_sent", "accepted_at", "accepted_by", "rejected_at", "reason", "result_ref",
              "delivered_at", "verified_at", "verify_ok", "verify_evidence", "reply_seen", "created_at",
              "updated_at"]


@pytest.fixture()
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner")
    return p


@pytest.fixture()
def calls(monkeypatch):
    """A stand-in accountability.dispatch recording end_live calls (and whether it ran inside the transaction)."""
    seen = []
    mod = types.ModuleType("accountability.dispatch")

    def end_live(con, oid, to, reason):
        seen.append((oid, to, reason, con.in_transaction))
        return 1
    mod.end_live = end_live
    monkeypatch.setitem(sys.modules, "accountability.dispatch", mod)
    import accountability
    monkeypatch.setattr(accountability, "dispatch", mod, raising=False)
    return seen


def _row(db, what, ref):
    return ledger.record(person="Dana Reyes", what=what, direction="promised", source="intake:imessage",
                         source_ref=ref, ts=NOW, now=NOW, path=db, similar=False, offer="want an agent to do it?",
                         owning_agent="gm")["id"]


def test_connect_creates_dispatch_attempt_v1_and_the_revision_column(db):
    con = ledger.connect(db)
    try:
        assert [r[1] for r in con.execute("PRAGMA table_info(dispatch_attempt)")] == V1_COLUMNS
        idx = {r[1]: r[2] for r in con.execute("PRAGMA index_list(dispatch_attempt)")}
        assert idx.get("dispatch_attempt_one_live") == 1          # unique
        sql = con.execute("SELECT sql FROM sqlite_master WHERE name='dispatch_attempt_one_live'").fetchone()[0]
        assert "WHERE state IN" in sql and "'verified'" in sql and "'rejected'" not in sql
        assert "revision" in [r[1] for r in con.execute("PRAGMA table_info(obligations)")]
    finally:
        con.close()


def test_an_existing_register_gains_revision_zero_and_keeps_its_rows(db):
    oid = _row(db, "send the venue shortlist", "v1:1")
    con = sqlite3.connect(db)
    with con:   # a register from before v1: no revision column, no dispatch table
        con.execute("ALTER TABLE obligations DROP COLUMN revision")
        con.execute("DROP TABLE dispatch_attempt")
    con.close()
    ledger.connect(db).close()
    assert ledger.get(oid, path=db)["revision"] == 0
    assert len(ledger.open_obligations(path=db)) == 1


def test_revise_bumps_the_counter_and_a_missing_row_is_none(db):
    oid = _row(db, "send the venue shortlist", "v1:2")
    assert ledger.revise(oid, "deliverable reworked", now=NOW, path=db) == 1
    assert ledger.revise(oid, "again", now=NOW, path=db) == 2
    assert ledger.get(oid, path=db)["revision"] == 2
    assert ledger.revise("obl_missing", "x", now=NOW, path=db) is None


def test_a_moved_due_date_never_revises_or_ends_a_live_attempt(db, calls):
    """A reschedule keeps accepted work going: the recipient gets a due-change notice from dispatch, not a new
    hand-off (postcall-dev review S1 on #1101)."""
    oid = _row(db, "send the venue shortlist", "v1:3")
    assert ledger.update_due(oid, "2027-01-09", evidence="moved to friday", now=NOW, path=db) is True
    r = ledger.get(oid, path=db)
    assert r["by_when"] == "2027-01-09" and r["revision"] == 0
    assert calls == []


def test_record_housekeeping_never_revises(db):
    oid = _row(db, "send the venue shortlist", "v1:4")
    ledger.record(person="Dana Reyes", what="send the venue shortlist by friday", direction="promised",
                  source="intake:imessage", source_ref="v1:5", ts=NOW, now=NOW, path=db, match_id=oid,
                  by_when="2027-01-09")    # a later sighting fills the empty by-when
    r = ledger.get(oid, path=db)
    assert r["by_when"] == "2027-01-09" and r["revision"] == 0


def test_each_hook_ends_live_attempts_inside_the_same_transaction(db, calls):
    a = _row(db, "send the venue shortlist", "v1:10")
    b = _row(db, "book the studio", "v1:11")
    c = _row(db, "draft the pricing memo", "v1:12")
    d = _row(db, "call about the contract", "v1:13")
    ledger.merge(a, b, now=NOW, path=db)
    ledger.mark_done(c, path=db)
    ledger.mark_dropped(d, path=db)
    ledger.revise(b, "deliverable reworked", now=NOW, path=db)
    assert calls == [(a, "superseded", f"merged_into:{b}", True),
                     (c, "cancelled", "row_done", True),
                     (d, "cancelled", "row_dropped", True),
                     (b, "superseded", "revised:1:deliverable reworked", True)]


def test_without_the_dispatch_module_the_hooks_do_nothing(db):
    a = _row(db, "send the venue shortlist", "v1:20")
    b = _row(db, "book the studio", "v1:21")
    ledger.merge(a, b, now=NOW, path=db)
    ledger.mark_done(b, path=db)
    assert ledger.get(a, path=db)["status"] == "dropped" and ledger.get(b, path=db)["status"] == "done"


def test_reassign_to_another_seat_cancels_the_old_recipients_attempt(db, calls):
    oid = _row(db, "send the venue shortlist", "v1:30")
    assert ledger.reassign(oid, "gm", path=db) is True                    # the same seat: no change of owner
    assert calls == []
    assert ledger.reassign(oid, "postcall-dev", path=db) is True
    assert calls == [(oid, "cancelled", "reassigned:postcall-dev", True)]
    assert ledger.reassign(oid, "grok-gm", expect_card="apr_other", path=db) is False   # row moved: nothing ends
    assert len(calls) == 1


def test_mark_delivered_cancels_a_live_attempt(db, calls):
    oid = _row(db, "send the venue shortlist", "v1:31")
    ledger.mark_delivered(oid, "apr_result", "https://example.test/doc", path=db)
    assert ledger.get(oid, path=db)["status"] == "delivered"
    assert calls == [(oid, "cancelled", "row_delivered", True)]
