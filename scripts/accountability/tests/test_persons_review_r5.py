"""#1037 review (fenced Claude BLOCKs): the propose CLI, row moves after an unalias, possessives in the
lone-first-name rule, stale retirement re-checked at apply."""
import json
import os
import sqlite3

import pytest

from accountability import ledger, persons, stakes

NOW = 1798790400  # 2027-01-01 05:00Z


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_TZ", "America/New_York")
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner")
    monkeypatch.setattr(stakes, "_people_live", lambda: [])
    monkeypatch.setattr(persons, "recording_speakers", lambda *a, **k: {})
    persons.reset_cache()
    yield p
    persons.reset_cache()


def _row(person, what, ref):
    return ledger.record(person=person, what=what, direction="promised", source="postcall",
                         source_ref=ref, ts=NOW - 3600, now=NOW - 3600, similar=False)["id"]


def _key(db, oid):
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT person_key FROM obligations WHERE id=?", (oid,)).fetchone()[0]
    finally:
        con.close()


def test_the_propose_cli_runs(db, tmp_path, capsys):
    _row("Dana", "send deck", "pocket:r1#a")
    _row("Dana Reyes", "send the brief", "pocket:r0#a")
    out = str(tmp_path / "prop.json")
    assert persons.main(["propose", "--out", out]) in (0, None)
    assert "stale" in json.load(open(out))
    assert oct(os.stat(out).st_mode & 0o777) == "0o600"


def test_a_row_answer_reaches_the_old_target_after_an_unalias(db):
    m = _row("Mark", "call about the lease", "pocket:r2#a")
    _row("Mark Quillon", "send the contract", "pocket:r1#a")
    persons.apply({"keys": {"medium": [{"alias_key": "mark", "person_key": "mark quillon", "display": "Mark Quillon",
                                        "rule": "forced"}]}, "rows": {}}, ("medium",), path=db, now=NOW, take_backup=False)
    persons.unalias("Mark", db)
    assert _key(db, m) == "mark"
    persons.apply({"keys": {}, "rows": {"high": [{"obligation_id": m, "old_key": "mark", "new_key": "mark quillon",
                                                  "new_person": "Mark Quillon", "rule": "questionnaire"}]}},
                  ("high",), path=db, now=NOW + 60, take_backup=False)
    assert _key(db, m) == "mark quillon"


def test_a_possessive_is_never_a_lone_first_name_holder(db):
    _row("Dana", "send deck", "pocket:r1#a")
    _row("Dana's assistant", "send the calendar", "pocket:r2#a")
    med = persons.propose(db, people=[], speakers={})["keys"]["medium"]
    assert "dana" not in {p["alias_key"] for p in med}


def test_a_stale_retirement_is_rechecked_at_apply(db):
    m = _row("Mark", "call about the lease", "pocket:r2#a")
    persons.apply({"keys": {"high": [{"alias_key": "mark", "person_key": "mark quillon", "display": "Mark Quillon",
                                      "rule": "forced"}]}, "rows": {}}, ("high",), path=db, now=NOW, take_backup=False)
    old = {"keys": {}, "rows": {}, "stale": [{"alias_key": "mark", "person_key": "mark tesso", "holders": []}]}
    persons.apply(old, ("stale",), path=db, now=NOW + 60, take_backup=False)   # names a different target
    assert _key(db, m) == "mark quillon"


# --- adversarial round on #1037 ---

def _alias(db, alias, key, display):
    persons.apply({"keys": {"high": [{"alias_key": alias, "person_key": key, "display": display, "rule": "forced"}]},
                   "rows": {}}, ("high",), path=db, now=NOW, take_backup=False)


def test_never_merge_on_linked_spellings_cuts_the_link_instead_of_splitting_the_person(db):
    _row("Dana Reyes", "send the brief", "pocket:r0#a")
    a = _row("Dana", "send deck", "pocket:r1#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    d = _row("Dee", "send the menu", "pocket:r2#a")
    _alias(db, "dee", "dana", "Dana")
    persons.never_merge("Dee", "Dana Reyes", db)
    persons.reset_cache()
    assert ledger.person_key("Dana") == "dana reyes" and ledger.person_key("Dee") == "dee"
    assert _key(db, a) == "dana reyes" and _key(db, d) == "dee"


def test_never_merge_on_the_upper_link_keeps_the_lower_one(db):
    _row("Dana Reyes", "send the brief", "pocket:r0#a")
    a = _row("Dana", "send deck", "pocket:r1#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    d = _row("Dee", "send the menu", "pocket:r2#a")
    _alias(db, "dee", "dana", "Dana")
    persons.never_merge("Dana", "Dana Reyes", db)
    persons.reset_cache()
    assert ledger.person_key("Dee") == "dana" and ledger.person_key("Dana") == "dana"
    assert _key(db, a) == "dana" and _key(db, d) == "dana"


def test_a_leftover_crossing_resolves_to_the_deepest_safe_ancestor(db):
    s = _row("S Okafor", "send the quote", "pocket:r1#a")
    _row("Sam Ortiz", "send the fleet proposal", "pocket:r0#a")
    con = ledger.connect(db)
    persons.ensure(con)
    with con:   # links and a ruling that predate the cut-on-record behaviour
        con.execute("INSERT INTO person_alias VALUES ('sam okafor','sam ortiz','Sam Ortiz',NULL,'old',1)")
        con.execute("INSERT INTO person_alias VALUES ('s okafor','sam okafor','Sam Okafor',NULL,'old',1)")
        con.execute("INSERT INTO person_never_merge (a_key, b_key, at) VALUES ('sam okafor','sam ortiz',1)")
    con.close()
    persons.reset_cache()
    assert ledger.person_key("S Okafor") == "sam okafor"
    persons.reapply_aliases(db, now=NOW + 60)
    assert _key(db, s) == "sam okafor"


def test_the_unalias_cli(db, capsys):
    a = _row("Dana", "send deck", "pocket:r1#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    assert persons.main(["unalias", "Dana"]) in (0, None)
    assert _key(db, a) == "dana"
