"""A declined row past its date is his own move: the person's brief lists it with the only-you items, though it
keeps its card and owning seat (issue #1043 item 3; postcall and intake both mark it only_you=1, 'reminder').
Names come from fictional_names.txt."""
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


def _promised(what, ref, **cols):
    oid = ledger.record(person="Dana Reyes", what=what, direction="promised", source="postcall", source_ref=ref,
                        ts=NOW - 3600, now=NOW - 3600, similar=False, offer="want an agent to do it?",
                        owning_agent="gm")["id"]
    ledger._set(oid, None, card_id="apr_synthetic_1", **cols)
    return oid


def _only_you(db, oid):
    con = sqlite3.connect(db)
    with con:
        con.execute("INSERT OR REPLACE INTO person_row_class (obligation_id, only_you, source, at)"
                    " VALUES (?,1,'reminder',?)",
                    (oid, NOW))
    con.close()


def test_a_declined_only_you_row_is_listed_with_the_only_you_items(db):
    declined = _promised("Dana gets the venue shortlist", "pocket:d1#a", status="declined")
    offered = _promised("Dana gets the pricing deck email", "pocket:d1#b", status="offered")
    briefs.refresh(NOW, db, people=PEOPLE, ics="")                  # creates person_row_class
    _only_you(db, declined)
    _only_you(db, offered)                                          # still with an agent: stays a job
    briefs.refresh(NOW, db, people=PEOPLE, ics="")
    b = briefs.get("dana reyes", db)
    assert [i["row_id"] for i in b["only_you"]] == [declined]
    assert declined not in {r for j in b["jobs"] for r in j["row_ids"]}
    assert offered in {r for j in b["jobs"] for r in j["row_ids"]}
