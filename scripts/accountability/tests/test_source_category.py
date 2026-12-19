"""evidence.source_category: the source recording's category on every postcall sighting (gm msg_53488c41).

friday-bridge's peer_api withholds excerpts from non-call recordings; the stamp makes that a stored field
instead of a meta.json read at serve time. Per evidence row: one obligation can come from a call and a message.
"""
import sqlite3

import pytest

from accountability import ledger


@pytest.fixture
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    return p


def _rec(**kw):
    base = dict(person="Dana Reyes", what="draft the pricing deck", direction="promised",
                source="postcall", source_ref="pocket:c1#src_1", ts=1797600000,
                excerpt='"I will draft the deck"', offer="want an agent to draft the deck?",
                owning_agent="gm")
    base.update(kw)
    return ledger.record(**base)


def test_a_sighting_stores_its_category_and_evidence_returns_it(db):
    r = _rec(source_category="call-external")
    (ev,) = ledger.evidence(r["id"])
    assert ev["source_category"] == "call-external"


def test_a_caller_that_passes_none_stores_null(db):
    r = _rec(source="intake:imessage", source_ref="im:1")
    (ev,) = ledger.evidence(r["id"])
    assert ev["source_category"] is None


def test_an_attached_sighting_keeps_its_own_category(db):
    a = _rec(source_category="call-client")
    b = _rec(source="intake:imessage", source_ref="im:2", match_id=a["id"])
    assert b["id"] == a["id"] and b["attached"] is True
    assert [e["source_category"] for e in ledger.evidence(a["id"])] == ["call-client", None]


def test_the_same_source_ref_twice_does_not_rewrite_the_category(db):
    r = _rec(source_category="call-external")
    again = _rec(source_category="fragment")
    assert again["new_evidence"] is False
    assert [e["source_category"] for e in ledger.evidence(r["id"])] == ["call-external"]


def test_a_fresh_db_has_the_column_in_its_create(db):
    ledger.connect().close()
    sql = sqlite3.connect(db).execute("SELECT sql FROM sqlite_master WHERE name='evidence'").fetchone()[0]
    assert "source_category" in sql


def test_an_existing_db_gains_the_column_and_keeps_its_rows(db):
    r = _rec()
    con = sqlite3.connect(db)
    con.execute("ALTER TABLE evidence DROP COLUMN source_category")
    con.commit(); con.close()
    assert "source_category" not in {c[1] for c in sqlite3.connect(db).execute("PRAGMA table_info(evidence)")}
    (ev,) = ledger.evidence(r["id"])                 # connect() migrates
    assert ev["source_category"] is None and ev["source_ref"] == "pocket:c1#src_1"


def test_two_first_connects_racing_the_alter_do_not_raise(db):
    # Intake (*/5), postcall, client_brief and peer_api all connect() to one file: two first connects can
    # both see the column missing. The loser's ALTER fails "duplicate column name" and carries on.
    ledger.connect().close()
    con = sqlite3.connect(db)
    con.execute("ALTER TABLE evidence DROP COLUMN source_category")
    con.commit()
    ledger._add_column(con, "evidence", "source_category", "TEXT")
    ledger._add_column(con, "evidence", "source_category", "TEXT")    # the racing second migrator
    assert [c[1] for c in con.execute("PRAGMA table_info(evidence)")].count("source_category") == 1


def test_a_due_change_row_stays_null(db):
    r = _rec(by_when="2026-12-02", source_category="call-external")
    assert ledger.update_due(r["id"], "2026-12-09", evidence="rescheduled", now=1797700000) is True
    assert [e["source_category"] for e in ledger.evidence(r["id"])] == ["call-external", None]


def test_merge_carries_the_category_with_the_row(db):
    keep = _rec(person="Lee Park", what="send the signed contract", source_ref="im:9",
                source="intake:imessage")
    dup = _rec(person="Lee Park", what="book the venue walkthrough", source_category="call-client",
               similar=False)
    assert dup["id"] != keep["id"]
    ledger.merge(dup["id"], keep["id"])
    cats = {e["source_ref"]: e["source_category"] for e in ledger.evidence(keep["id"])}
    assert cats == {"im:9": None, "pocket:c1#src_1": "call-client"}
