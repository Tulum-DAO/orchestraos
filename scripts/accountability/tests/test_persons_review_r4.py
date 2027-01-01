"""#1035 review round 4 (adversarial + fenced BLOCKs): never-merge provenance, stale retirement needs its
own level, one-way variant merges, one never-merge rule for reads and writes (chains included)."""
import sqlite3

import pytest

from accountability import ledger, persons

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


def _row(person, what, ref):
    return ledger.record(person=person, what=what, direction="promised", source="postcall",
                         source_ref=ref, ts=NOW - 3600, now=NOW - 3600, similar=False)["id"]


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


TWO_MARKS = [{"id": "p_mq", "name": "Mark Quillon", "aliases": ["Mark"], "relationship": "client"},
             {"id": "p_mt", "name": "Mark Tesso", "aliases": [], "relationship": "vendor"}]


def test_an_unalias_never_merge_does_not_hide_a_holder(db):
    t = _row("Mark Tesso", "send the bid", "pocket:r1#a")
    m = _row("Mark", "call about the lease", "pocket:r2#a")
    _alias(db, "mark", "mark tesso", "Mark Tesso", level="medium")
    persons.unalias("Mark", db)                       # writes never(mark, mark tesso) as provenance 'unalias'
    prop = persons.propose(db, people=TWO_MARKS, speakers={})
    assert "mark" not in {p["alias_key"] for p in prop["keys"]["high"]}
    persons.apply(prop, ("high",), path=db, now=NOW + 60, take_backup=False)
    assert _key(db, m) == "mark" and _key(db, t) == "mark tesso"


def test_stale_aliases_are_retired_only_when_asked(db):
    m = _row("Mark", "call about the lease", "pocket:r2#a")
    _alias(db, "mark", "mark quillon", "Mark Quillon")
    _row("Mark Tesso", "send the bid", "pocket:r3#a")
    prop = persons.propose(db, people=TWO_MARKS, speakers={})
    assert [s["alias_key"] for s in prop["stale"]] == ["mark"]
    persons.apply(prop, ("high", "medium"), path=db, now=NOW + 60, take_backup=False)
    assert _key(db, m) == "mark quillon"              # a routine apply leaves it
    persons.apply(prop, ("stale",), path=db, now=NOW + 120, take_backup=False)
    assert _key(db, m) == "mark"


def test_a_middle_initial_spelling_of_the_same_person_is_not_a_second_holder(db):
    _row("Dana", "send deck", "pocket:r1#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    _row("Dana M. Reyes", "book the venue", "pocket:r2#a")
    _alias(db, "dana m reyes", "dana reyes", "Dana Reyes")
    prop = persons.propose(db, people=[], speakers={})
    assert prop["stale"] == []


def test_a_possessive_descriptor_is_not_a_holder(db):
    _row("Dana", "send deck", "pocket:r1#a")
    _row("Dana Reyes", "send the brief", "pocket:r0#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    _row("Dana's assistant", "send the calendar", "pocket:r2#a")
    assert persons.propose(db, people=[], speakers={})["stale"] == []


def test_the_variant_rule_proposes_one_direction_toward_the_better_attested_spelling(db):
    for i in range(2):
        _row("Dana Reyes", f"send deck {i}", f"pocket:r{i}#a")
    _row("Danna Reyes", "book the venue", "pocket:r9#a")
    med = persons.propose(db, people=[], speakers={})["keys"]["medium"]
    assert [(p["alias_key"], p["person_key"]) for p in med] == [("danna reyes", "dana reyes")]


def test_sibling_never_merge_keeps_reads_and_sweeps_in_step(db):
    a = _row("Dana Reyes", "send deck", "pocket:r0#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    _alias(db, "dee", "dana reyes", "Dana Reyes")
    con = sqlite3.connect(db)
    with con:   # a sibling pair recorded before never_merge refused them (r6): reads and sweeps still agree
        con.execute("INSERT INTO person_never_merge (a_key, b_key, at) VALUES ('dee','dana',1)")
    con.close()
    persons.reset_cache()
    read = ledger.person_key("Dana")
    con = sqlite3.connect(db)
    with con:   # a row written under the raw spelling
        con.execute("UPDATE obligations SET person='Dana', person_key='dana' WHERE id=?", (a,))
    con.close()
    persons.reapply_aliases(db, now=NOW + 60)
    assert _key(db, a) == read                        # the sweep puts it where a new sighting would land


def test_never_merge_on_a_higher_link_of_a_chain_holds(db):
    s = _row("S Okafor", "send the quote", "pocket:r1#a")
    _alias(db, "sam okafor", "sam ortiz", "Sam Ortiz")
    persons.never_merge("Sam Okafor", "Sam Ortiz", db)
    con = sqlite3.connect(db)
    with con:   # a link added below before the ruling existed
        con.execute("INSERT INTO person_alias VALUES ('s okafor','sam okafor','Sam Okafor',NULL,'old',1)")
    con.close()
    persons.reset_cache()
    assert ledger.person_key("S Okafor") != "sam ortiz"
    persons.reapply_aliases(db, now=NOW + 60)
    assert _key(db, s) != "sam ortiz"


def test_unalias_leaves_a_row_pinned_on_the_root(db):
    _row("Dana Reyes", "send deck", "pocket:r0#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    live = _row("Dana", "send the invoice", "wa:7")
    persons.apply({"keys": {}, "rows": {"high": [{"obligation_id": live, "old_key": "dana reyes", "new_key": "sam ortiz",
                                                  "new_person": "Sam Ortiz", "rule": "correction"}]}},
                  ("high",), path=db, now=NOW, take_backup=False)
    assert persons.undo(live, db)                     # back on dana reyes, pinned there
    persons.unalias("Dana", db)
    assert _key(db, live) == "dana reyes"


def test_take_person_reads_its_own_register(db, tmp_path):
    other = str(tmp_path / "shadow" / "obligations.db")
    _row("Dana Reyes", "send deck", "pocket:r0#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")    # live register only
    oid = ledger.record(person="Dana", what="send the invoice", direction="promised", source="postcall",
                        source_ref="p:1", ts=NOW, now=NOW, similar=False, path=other)["id"]
    ledger.record(person="Dana Reyes", what="send the invoice", direction="promised", source="postcall",
                  source_ref="p:2", ts=NOW, now=NOW, match_id=oid, replace_person=True, path=other)
    assert _q(other, "SELECT person FROM obligations WHERE id=?", oid) == [("Dana Reyes",)]
