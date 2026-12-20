"""reassign: move a row to another owning seat only if it has not moved since the caller read it."""
import pytest

from accountability import ledger


@pytest.fixture
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    return p


def _row(**kw):
    base = dict(person="Dana Reyes", what="send the pricing sheet", direction="promised",
                source="intake:whatsapp", source_ref="wa:1", ts=1_800_000_000,
                offer="want pm-dana to send it?", owning_agent="pm-dana")
    base.update(kw)
    return ledger.record(**base)["id"]


def test_an_open_row_moves_to_the_new_seat(db):
    oid = _row()
    assert ledger.reassign(oid, "pm-sam")
    assert ledger.get(oid)["owning_agent"] == "pm-sam"


def test_a_handed_row_moves_when_its_card_is_the_one_read(db):
    oid = _row()
    ledger.mark_offered(oid, "apr_1")
    ledger.mark_handed(oid)
    assert ledger.reassign(oid, "pm-sam", expect_card="apr_1")
    assert ledger.get(oid)["owning_agent"] == "pm-sam"


def test_a_row_carded_since_it_was_read_is_left_alone(db):
    oid = _row()
    ledger.mark_offered(oid, "apr_new")
    assert not ledger.reassign(oid, "pm-sam", expect_card=None)
    assert ledger.get(oid)["owning_agent"] == "pm-dana"


@pytest.mark.parametrize("mark", ["mark_done", "mark_dropped"])
def test_a_closed_row_is_false(db, mark):
    oid = _row()
    getattr(ledger, mark)(oid)
    assert not ledger.reassign(oid, "pm-sam")


def test_finished_work_is_not_reassigned(db):
    oid = _row()
    ledger.mark_offered(oid, "apr_1")
    ledger.mark_delivered(oid, "apr_res")
    assert not ledger.reassign(oid, "pm-sam", expect_card="apr_1")
    assert ledger.get(oid)["owning_agent"] == "pm-dana"


def test_an_unknown_row_is_false(db):
    _row()
    assert ledger.reassign("obl_nope", "pm-sam") is False


def test_a_caller_can_exclude_handed_rows(db):
    oid = _row()
    ledger.mark_offered(oid, "apr_1")
    ledger.mark_handed(oid)
    assert not ledger.reassign(oid, "pm-sam", expect_card="apr_1", statuses=("open", "offered", "declined"))
    assert ledger.get(oid)["owning_agent"] == "pm-dana"


def test_statuses_can_never_widen_to_finished_work(db):
    oid = _row()
    with pytest.raises(ValueError):
        ledger.reassign(oid, "pm-sam", statuses=("open", "delivered"))
