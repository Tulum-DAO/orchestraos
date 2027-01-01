"""#1024 review round 3 (fenced Claude + adversarial BLOCKs): unalias completeness, first names held by
two people, never-merge for new sightings, path-correct alias lookups."""
import sqlite3

import pytest

from accountability import briefs, ledger, persons

NOW = 1798790400  # 2027-01-01 05:00Z


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_TZ", "America/New_York")
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner")
    persons.reset_cache()
    yield p
    persons.reset_cache()


def _row(person, what, ref, path=None):
    return ledger.record(person=person, what=what, direction="promised", source="postcall",
                         source_ref=ref, ts=NOW - 3600, now=NOW - 3600, similar=False, path=path)["id"]


def _alias(db, alias, key, display, level="high"):
    return persons.apply({"keys": {level: [{"alias_key": alias, "person_key": key, "display": display,
                                            "rule": "forced"}]}, "rows": {}},
                         (level,), path=db, now=NOW, take_backup=False)


def _q(db, sql, *args):
    con = sqlite3.connect(db)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _key(db, oid):
    return _q(db, "SELECT person_key FROM obligations WHERE id=?", oid)[0][0]


# --- unalias completeness ---

def test_unalias_moves_back_rows_recorded_while_the_alias_was_live(db):
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    live = _row("Dana", "send the invoice", "wa:7")      # recorded straight onto the canonical key
    assert _key(db, live) == "dana reyes"
    assert persons.unalias("Dana", db) == 1
    assert _q(db, "SELECT person, person_key FROM obligations WHERE id=?", live) == [("Dana", "dana")]


def test_unalias_of_the_upper_link_when_the_lower_link_was_added_second(db):
    _row("Dana Reyes", "send deck", "pocket:r0#a")
    a = _row("Dana", "send invoice", "pocket:r1#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    d = _row("Dee", "send the menu", "pocket:r2#a")
    _alias(db, "dee", "dana", "Dana")                    # logged as dee -> dana reyes
    assert _key(db, d) == "dana reyes"
    persons.unalias("Dana", db)
    assert ledger.person_key("Dee") == "dana"
    assert _key(db, d) == "dana" and _key(db, a) == "dana"
    assert persons.reapply_aliases(db, now=NOW + 60) == 0


def test_unalias_reaches_rows_a_sweep_moved_through_a_chain(db):
    _row("Dana Reyes", "send deck", "pocket:r0#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    _alias(db, "dee", "dana", "Dana")
    con = sqlite3.connect(db)
    with con:   # a row written under the raw spelling by older code
        con.execute("UPDATE obligations SET person_key='dee', person='Dee' WHERE id IN"
                    " (SELECT id FROM obligations LIMIT 0)")
    con.close()
    d = ledger.record(person="x", what="placeholder", direction="promised", source="postcall",
                      source_ref="pocket:r9#a", ts=NOW, now=NOW, similar=False)["id"]
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE obligations SET person='Dee', person_key='dee' WHERE id=?", (d,))
    con.close()
    assert persons.reapply_aliases(db, now=NOW) == 1 and _key(db, d) == "dana reyes"
    persons.unalias("Dana", db)
    assert _key(db, d) == "dana"


def test_unalias_does_not_half_unwind_through_a_row_correction(db):
    a = _row("Dana", "send deck", "pocket:r1#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    persons.apply({"keys": {}, "rows": {"high": [{"obligation_id": a, "old_key": "dana reyes", "new_key": "sam ortiz",
                                                  "new_person": "Sam Ortiz", "rule": "correction"}]}},
                  ("high",), path=db, now=NOW, take_backup=False)
    _alias(db, "sam ortiz", "samuel ortiz", "Samuel Ortiz")
    persons.unalias("Dana", db)
    assert _key(db, a) == "samuel ortiz"


# --- a first name two people carry ---

MARKS = [{"id": "p_mp", "name": "Mark Perlmutter", "aliases": ["Mark"], "relationship": "client"}]


def test_a_first_name_the_register_gives_a_second_holder_is_never_aliased(db):
    _row("Mark Smith", "send the bid", "pocket:r1#a")
    m = _row("Mark", "call about the lease", "pocket:r2#a")
    prop = persons.propose(db, people=MARKS, speakers={})
    assert "mark" not in {p["alias_key"] for p in prop["keys"]["high"] + prop["keys"]["medium"]}
    assert "mark" in {p["alias_key"] for p in prop["keys"]["ambiguous"]}
    persons.apply(prop, ("high", "medium"), path=db, now=NOW, take_backup=False)
    assert _key(db, m) == "mark"


def test_an_existing_first_name_alias_is_retired_when_a_second_holder_appears(db):
    m = _row("Mark", "call about the lease", "pocket:r2#a")
    persons.apply(persons.propose(db, people=MARKS, speakers={}), ("high",), path=db, now=NOW, take_backup=False)
    assert _key(db, m) == "mark perlmutter"
    _row("Mark Smith", "send the bid", "pocket:r3#a")
    prop = persons.propose(db, people=MARKS, speakers={})
    assert [s["alias_key"] for s in prop["stale"]] == ["mark"]
    persons.apply(prop, ("high",), path=db, now=NOW + 60, take_backup=False)
    assert ledger.person_key("Mark") == "mark" and _key(db, m) == "mark"


# --- never-merge for new sightings ---

def test_never_merge_recorded_after_an_alias_stops_new_sightings_folding(db):
    _row("Sam Ortiz", "send the fleet proposal", "pocket:r1#a")
    _alias(db, "sam okafor", "sam ortiz", "Sam Ortiz")
    persons.never_merge("Sam Okafor", "Sam Ortiz", db)
    assert ledger.person_key("Sam Okafor") == "sam okafor"


# --- lookups use the register they were given ---

def test_record_keys_rows_with_the_aliases_of_its_own_register(db, tmp_path):
    other = str(tmp_path / "shadow" / "obligations.db")
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")       # live register only
    oid = _row("Dana", "send invoice", "pocket:r2#a", path=other)
    assert _q(other, "SELECT person_key FROM obligations WHERE id=?", oid) == [("dana",)]


def test_ranked_never_returns_one_person_twice(db):
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    _row("Dana", "send invoice", "pocket:r2#a")
    briefs.refresh(NOW, db, people=[], ics="")           # two briefs: dana, dana reyes
    _alias(db, "dana", "dana reyes", "Dana Reyes")       # before the next refresh
    keys = [b["person_key"] for b in briefs.ranked(5, db)]
    assert len(keys) == len(set(keys))


def test_applying_the_same_alias_twice_changes_nothing(db):
    _row("Dana", "send deck", "pocket:r1#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    at = _q(db, "SELECT at FROM person_alias")
    assert _alias(db, "dana", "dana reyes", "Dana Reyes")["aliases"] == 0
    assert _q(db, "SELECT at FROM person_alias") == at


def test_never_merge_with_the_other_holder_keeps_a_first_name_alias(db):
    m = _row("Mark", "call about the lease", "pocket:r2#a")
    persons.apply(persons.propose(db, people=MARKS, speakers={}), ("high",), path=db, now=NOW, take_backup=False)
    _row("Mark Smith", "send the bid", "pocket:r3#a")
    persons.never_merge("Mark", "Mark Smith", db)     # "Mark" is never Mark Smith: one holder left
    prop = persons.propose(db, people=MARKS, speakers={})
    assert prop["stale"] == []
    persons.apply(prop, ("high",), path=db, now=NOW + 60, take_backup=False)
    assert _key(db, m) == "mark perlmutter" and ledger.person_key("Mark") == "mark perlmutter"
