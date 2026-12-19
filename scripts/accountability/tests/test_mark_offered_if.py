"""mark_offered_if: a card filer links its card only if the row is still in the state it filed for."""
import pytest

from accountability import ledger


@pytest.fixture
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    return p


def _row(**kw):
    base = dict(person="Dana Reyes", what="send the pricing sheet", direction="promised",
                source="intake:whatsapp", source_ref="wa:1", ts=1_800_000_000)
    base.update(kw)
    return ledger.record(**base)["id"]


def test_an_uncarded_open_row_is_linked(db):
    oid = _row()
    assert ledger.mark_offered_if(oid, "apr_x", offer="want pm-dana to send it?", owning_agent="pm-dana")
    r = ledger.get(oid)
    assert (r["status"], r["card_id"], r["offer"], r["owning_agent"]) == \
        ("offered", "apr_x", "want pm-dana to send it?", "pm-dana")


def test_a_row_carded_meanwhile_is_left_alone(db):
    oid = _row()
    ledger.mark_offered(oid, "apr_other")
    assert not ledger.mark_offered_if(oid, "apr_x", offer="o", owning_agent="pm-dana")
    assert ledger.get(oid)["card_id"] == "apr_other"


def test_a_declined_row_is_relinked_only_from_the_card_it_had(db):
    oid = _row()
    ledger.mark_offered(oid, "apr_old")
    ledger.mark_declined(oid)
    assert not ledger.mark_offered_if(oid, "apr_new", offer="o", owning_agent="pm-dana",
                                      expect_status="declined", expect_card="apr_wrong")
    assert ledger.mark_offered_if(oid, "apr_new", offer="o", owning_agent="pm-dana",
                                  expect_status="declined", expect_card="apr_old")
    r = ledger.get(oid)
    assert (r["status"], r["card_id"]) == ("offered", "apr_new")


def test_an_unknown_row_is_false_not_an_error(db):
    _row()
    assert ledger.mark_offered_if("obl_nope", "apr_x", offer="o", owning_agent="pm-dana") is False
