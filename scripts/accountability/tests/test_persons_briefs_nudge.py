"""The "draft ready" nudge on an owed brief line (gm msg_d65b9593; postcall nudge.py writes nudge_draft).

A fresh register has the table (briefs' own schema), so refresh never depends on postcall having run. The
draft shows only on an owed item whose row is open; done or dropped rows and a NULL text show none. A change
to the draft text, and nothing else, re-fingerprints the brief. Names come from fictional_names.txt."""
import sqlite3

import pytest

from accountability import briefs, ledger, persons

NOW = 1798790400  # 2027-01-01 05:00Z
PEOPLE = [{"id": "p_dana", "name": "Dana Reyes", "aliases": ["Dana"], "relationship": "client"}]


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_TZ", "America/New_York")
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner")
    persons.reset_cache()
    yield p
    persons.reset_cache()


def _owed(what, ref):
    return ledger.record(person="Dana Reyes", what=what, direction="owed", source="postcall", source_ref=ref,
                         ts=NOW - 3600, now=NOW - 3600, similar=False)["id"]


def _draft(db, oid, text):
    con = sqlite3.connect(db)
    with con:
        con.execute("INSERT OR REPLACE INTO nudge_draft (obligation_id, text, source, prompt_version, attempts, at)"
                    " VALUES (?,?,'postcall','nudge-v1',1,?)", (oid, text, NOW))
    con.close()


def _refresh(db):
    return briefs.refresh(NOW, db, people=PEOPLE, ics="")


def test_a_fresh_register_refreshes_and_has_the_table(db):
    _owed("Dana sends the signed contract", "pocket:n1#a")        # no postcall sweep ever ran here
    assert _refresh(db)["written"] == 1
    con = sqlite3.connect(db)
    assert con.execute("SELECT name FROM sqlite_master WHERE name='nudge_draft'").fetchone()
    con.close()


def test_the_draft_shows_only_on_an_open_owed_row_with_text(db):
    a = _owed("Dana sends the signed contract", "pocket:n2#a")
    b = _owed("Dana books the venue walkthrough", "pocket:n2#b")
    c = _owed("Dana shares the budget sheet", "pocket:n2#c")
    d = _owed("Dana sends the floor plan", "pocket:n2#d")
    _refresh(db)                                                     # creates the table
    _draft(db, d, "Hey Dana, the floor plan?")
    ledger.mark_declined(d, db)                                      # live on the brief, but not open
    _draft(db, a, "Hey Dana, any luck with the contract?")
    _draft(db, b, None)                                              # drafting failed: nothing to show
    _draft(db, c, "Hey Dana, the budget sheet?")
    ledger.mark_done(c, db)
    _refresh(db)
    owed = {i["row_id"]: i for i in briefs.get("dana reyes", db)["owed"]}
    assert owed[a]["draft"] == "Hey Dana, any luck with the contract?"
    assert "draft" not in owed[b]
    assert c not in owed
    assert d in owed and "draft" not in owed[d]


def test_a_draft_text_change_alone_refingerprints_the_brief(db):
    a = _owed("Dana sends the signed contract", "pocket:n3#a")
    assert _refresh(db)["written"] == 1
    assert _refresh(db) == {"written": 0, "unchanged": 1, "dropped": 0}
    _draft(db, a, "Hey Dana, any luck with the contract?")
    assert _refresh(db)["written"] == 1
    assert _refresh(db) == {"written": 0, "unchanged": 1, "dropped": 0}
    _draft(db, a, "Dana, did the contract go out?")
    assert _refresh(db)["written"] == 1
    assert briefs.get("dana reyes", db)["owed"][0]["draft"] == "Dana, did the contract go out?"
