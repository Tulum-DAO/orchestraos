"""#1024 review round 2 (codex BLOCKs): transitive never-merge, unalias graph, placement on correction,
stale queue proposals, fingerprint inputs."""
import sqlite3

import pytest

from accountability import briefs, ledger, persons

NOW = 1798790400  # 2027-01-01 05:00Z

PEOPLE = [{"id": "p_dana", "name": "Dana Reyes", "aliases": [], "relationship": "client"}]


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


def _alias(db, alias, key, display):
    return persons.apply({"keys": {"high": [{"alias_key": alias, "person_key": key, "display": display,
                                             "rule": "forced"}]}, "rows": {}},
                         ("high",), path=db, now=NOW, take_backup=False)


def _q(db, sql, *args):
    con = sqlite3.connect(db)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _key(db, oid):
    return _q(db, "SELECT person_key FROM obligations WHERE id=?", oid)[0][0]


def test_never_merge_holds_across_an_alias_chain(db):
    d = _row("Dee", "send deck", "pocket:r1#a")
    persons.never_merge("Dee", "Sam Ortiz", db)
    _alias(db, "dee", "dana", "Dana")
    out = _alias(db, "dana", "sam ortiz", "Sam Ortiz")
    assert out["aliases"] == 0
    assert _key(db, d) == "dana" and ledger.person_key("Dee") == "dana"


def test_unalias_of_a_middle_link_keeps_the_rest_of_the_chain(db):
    d = _row("Dee", "send deck", "pocket:r1#a")
    a = _row("Dana", "send invoice", "pocket:r2#a")
    _alias(db, "dee", "dana", "Dana")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    assert _key(db, d) == _key(db, a) == "dana reyes"
    persons.unalias("Dana", db)
    assert ledger.person_key("Dana") == "dana" and ledger.person_key("Dee") == "dana"
    assert _key(db, d) == "dana" and _key(db, a) == "dana"
    assert persons.reapply_aliases(db, now=NOW + 60) == 0


def test_unalias_of_the_first_link_after_a_chain_puts_its_rows_back(db):
    d = _row("Dee", "send deck", "pocket:r1#a")
    _alias(db, "dee", "dana", "Dana")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    assert persons.unalias("Dee", db) == 1
    assert _q(db, "SELECT person, person_key FROM obligations WHERE id=?", d) == [("Dee", "dee")]
    assert ledger.person_key("Dee") == "dee"
    assert persons.reapply_aliases(db, now=NOW + 60) == 0


def test_a_row_correction_clears_the_old_placement_and_undo_brings_it_back(db):
    a = _row(ledger.UNKNOWN_PERSON, "intro the insurance agent", "pocket:solo#a")
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    persons.apply(persons.propose(db, people=PEOPLE, speakers={"solo": ["Dana Reyes"]}), ("high", "medium"),
                  path=db, now=NOW, take_backup=False)
    assert _q(db, "SELECT via_key FROM person_placement WHERE obligation_id=?", a) == [("dana reyes",)]
    persons.apply({"keys": {}, "rows": {"high": [{"obligation_id": a, "old_key": "dana reyes", "new_key": "sam ortiz",
                                                  "new_person": "Sam Ortiz", "rule": "shaw_correction"}]}},
                  ("high",), path=db, now=NOW, take_backup=False)
    assert _q(db, "SELECT * FROM person_placement WHERE obligation_id=?", a) == []
    assert persons.undo(a, db)
    assert _q(db, "SELECT via_key FROM person_placement WHERE obligation_id=?", a) == [("dana reyes",)]


def test_a_stale_queue_proposal_does_not_requeue_a_resolved_row(db):
    b = _row(ledger.UNKNOWN_PERSON, "send the rates", "pocket:group#a")
    prop = persons.propose(db, people=PEOPLE, speakers={"group": []})
    assert [q["obligation_id"] for q in prop["rows"]["queue"]] == [b]
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE obligations SET person='Sam Ortiz', person_key='sam ortiz' WHERE id=?", (b,))
    con.close()
    persons.apply(prop, ("high",), path=db, now=NOW, take_backup=False)
    assert _q(db, "SELECT * FROM unattributed_queue") == []


def test_undo_removes_a_queue_entry_the_row_did_not_have_before(db):
    a = _row("Dana", "send deck", "pocket:r1#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    con = sqlite3.connect(db)
    with con:   # queued after the rewrite
        con.execute("INSERT INTO unattributed_queue (obligation_id, candidates, tried, at) VALUES (?,?,?,?)",
                    (a, "[]", "context", NOW))
    con.close()
    assert persons.undo(a, db)
    assert _q(db, "SELECT * FROM unattributed_queue") == []


def test_a_role_note_rewrites_the_brief(db):
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    briefs.refresh(NOW, db, people=PEOPLE, ics="")
    con = briefs.connect(db)
    with con:
        con.execute("INSERT INTO person_note (person_key, role, source, at) VALUES ('dana reyes','CEO, Acme','gm',1)")
    con.close()
    assert briefs.refresh(NOW, db, people=PEOPLE, ics="")["written"] == 1


def test_a_brief_is_rebuilt_when_the_hour_turns(db):
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    briefs.refresh(NOW, db, people=PEOPLE, ics="")
    assert briefs.refresh(NOW + 600, db, people=PEOPLE, ics="")["unchanged"] == 1
    assert briefs.refresh(NOW + 3600, db, people=PEOPLE, ics="")["written"] == 1


# --- round 2, Claude reviewer ---

def test_the_next_propose_apply_does_not_redo_an_unalias(db):
    a = _row("Dana", "send deck", "pocket:r1#a")
    people = [{"id": "p_dana", "name": "Dana Reyes", "aliases": ["Dana"], "relationship": "client"}]
    persons.apply(persons.propose(db, people=people, speakers={}), ("high",), path=db, now=NOW, take_backup=False)
    assert _key(db, a) == "dana reyes"
    persons.unalias("Dana", db)
    persons.apply(persons.propose(db, people=people, speakers={}), ("high",), path=db, now=NOW + 60, take_backup=False)
    assert _key(db, a) == "dana"


def test_propose_refuses_without_owner_names(db, monkeypatch):
    monkeypatch.setenv("OWNER_NAMES", "")
    with pytest.raises(RuntimeError):
        persons.propose(db, people=PEOPLE, speakers={})


def test_an_existing_alias_is_not_silently_retargeted(db):
    _row("Dana", "send deck", "pocket:r1#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    assert _alias(db, "dana", "dana ruiz", "Dana Ruiz")["aliases"] == 0
    assert ledger.person_key("Dana") == "dana reyes"


def test_a_leftover_cycle_resolves_each_member_to_itself(db):
    persons.ensure(ledger.connect(db))
    con = sqlite3.connect(db)
    with con:
        con.executemany("INSERT INTO person_alias VALUES (?,?,?,NULL,'old',1)", [("x", "y", "Y"), ("y", "x", "X")])
    con.close()
    persons.reset_cache()
    assert ledger.person_key("x") == "x" and ledger.person_key("y") == "y"


def test_a_pin_yields_to_an_explicit_row_move(db):
    a = _row("Dana", "send deck", "pocket:r1#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    assert persons.undo(a, db)          # pinned on "dana"
    persons.apply({"keys": {}, "rows": {"high": [{"obligation_id": a, "old_key": "dana", "new_key": "sam ortiz",
                                                  "new_person": "Sam Ortiz", "rule": "questionnaire"}]}},
                  ("high",), path=db, now=NOW, take_backup=False)
    assert _key(db, a) == "sam ortiz"


def test_get_resolves_aliases_against_its_own_register(db, tmp_path, monkeypatch):
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    _row("Dana", "send invoice", "pocket:r2#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    briefs.refresh(NOW, db, people=PEOPLE, ics="")
    monkeypatch.setenv("ACCOUNTABILITY_DB", str(tmp_path / "other.db"))
    persons.reset_cache()
    assert briefs.get("Dana", db)["person_key"] == "dana reyes"
    assert [b["person_key"] for b in briefs.ranked(3, db)] == ["dana reyes"]
