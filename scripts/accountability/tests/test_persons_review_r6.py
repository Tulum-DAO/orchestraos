"""#1037 review round 6 (adversarial BLOCKs): a row put back by undo stays visible under its own key (brief,
ranked list, the next sighting of it), and never-merge between two spellings of one person refuses rather
than cutting a link picked by argument order."""
import json
import sqlite3

import pytest

from accountability import briefs, ledger, persons, stakes

NOW = 1798790400  # 2027-01-01 05:00Z


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_TZ", "America/New_York")
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner")
    monkeypatch.setattr(stakes, "_people_live", lambda: [])
    monkeypatch.setattr(stakes, "_ics_live", lambda: "")
    monkeypatch.setattr(persons, "recording_speakers", lambda *a, **k: {})
    persons.reset_cache()
    yield p
    persons.reset_cache()


def _row(person, what, ref):
    return ledger.record(person=person, what=what, direction="promised", source="postcall",
                         source_ref=ref, ts=NOW - 3600, now=NOW - 3600, similar=False)["id"]


def _q(db, sql, args=()):
    con = sqlite3.connect(db)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _alias(db, a, k, display):
    persons.apply({"keys": {"high": [{"alias_key": a, "person_key": k, "display": display, "rule": "forced"}]},
                   "rows": {}}, ("high",), path=db, now=NOW, take_backup=False)
    persons.reset_cache()


def _undone(db):
    _row("Tomas Vell", "send the fleet quote", "pocket:r0#a")
    x = _row("Tomas", "send the deck", "pocket:r1#a")
    _alias(db, "tomas", "tomas vell", "Tomas Vell")
    assert persons.undo(x, db)
    persons.reset_cache()
    briefs.refresh(now=NOW, people=[], ics="", force=True)
    return x


def test_an_undone_row_keeps_its_own_brief(db):
    x = _undone(db)
    b = briefs.get("Tomas", db)
    assert b is not None and b["person_key"] == "tomas"
    assert briefs.get("Tomas Vell", db)["person_key"] == "tomas vell"
    assert {b["person_key"] for b in briefs.ranked(5, db)} == {"tomas", "tomas vell"}
    assert _q(db, "SELECT person_key FROM obligations WHERE id=?", (x,))[0][0] == "tomas"


def test_the_next_sighting_of_an_undone_row_attaches_to_it(db):
    x = _undone(db)
    r = ledger.record(person="Tomas", what="send the deck", direction="promised", source="intake:wa",
                      source_ref="intake:wa:77", ts=NOW, now=NOW, sender="Tomas")
    assert r["id"] == x and r["attached"]
    assert _q(db, "SELECT count(*) FROM obligations")[0][0] == 2


@pytest.mark.parametrize("order", [("Dana", "Dee"), ("Dee", "Dana")])
def test_never_merge_on_two_siblings_refuses_in_either_order(db, order):
    _row("Dana Reyes", "send the brief", "pocket:r0#a")
    a = _row("Dana", "send deck", "pocket:r1#a")
    d = _row("Dee", "send menu", "pocket:r2#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    _alias(db, "dee", "dana reyes", "Dana Reyes")
    with pytest.raises(ValueError) as e:
        persons.never_merge(*order, db)
    assert "dana -> dana reyes" in str(e.value) and "dee -> dana reyes" in str(e.value)
    assert sorted(_q(db, "SELECT alias_key, person_key FROM person_alias")) == [("dana", "dana reyes"),
                                                                                 ("dee", "dana reyes")]
    assert _q(db, "SELECT count(*) FROM person_never_merge")[0][0] == 0
    assert {k for (k,) in _q(db, "SELECT person_key FROM obligations WHERE id IN (?,?)", (a, d))} == {"dana reyes"}


def test_the_never_merge_cli_names_what_it_did(db, capsys):
    _row("Dana Reyes", "send the brief", "pocket:r0#a")
    _row("Dana", "send deck", "pocket:r1#a")
    _row("Dee", "send menu", "pocket:r2#a")
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    _alias(db, "dee", "dana reyes", "Dana Reyes")
    assert persons.main(["never-merge", "Dana", "Dee"]) == 2
    assert "refused" in capsys.readouterr().out
    assert persons.main(["never-merge", "Dana", "Dana Reyes"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["links_cut"] == ["dana -> dana reyes"]


def test_owner_names_with_no_usable_spelling_fail_closed(db, monkeypatch):
    monkeypatch.setenv("OWNER_NAMES", "!!!, ?")
    with pytest.raises(RuntimeError):
        persons.propose(db, people=[], speakers={})


# fenced BLOCKs on 6f707814


def test_a_never_merge_ruling_after_an_unalias_blocks_row_moves(db):
    m = _row("Mark", "call about the lease", "pocket:r2#a")
    _row("Mark Quillon", "send the contract", "pocket:r1#a")
    _alias(db, "mark", "mark quillon", "Mark Quillon")
    persons.unalias("Mark", db)
    persons.never_merge("Mark", "Mark Quillon", db)
    assert _q(db, "SELECT source FROM person_never_merge WHERE a_key='mark'") == [("explicit",)]
    persons.apply({"keys": {}, "rows": {"high": [{"obligation_id": m, "old_key": "mark", "new_key": "mark quillon",
                                                  "new_person": "Mark Quillon", "rule": "questionnaire"}]}},
                  ("high",), path=db, now=NOW + 60, take_backup=False)
    assert _q(db, "SELECT person_key FROM obligations WHERE id=?", (m,))[0][0] == "mark"


def test_a_ruling_in_the_other_order_upgrades_the_unalias_record(db):
    _row("Mark", "call about the lease", "pocket:r2#a")
    _row("Mark Quillon", "send the contract", "pocket:r1#a")
    _alias(db, "mark", "mark quillon", "Mark Quillon")
    persons.unalias("Mark", db)
    persons.never_merge("Mark Quillon", "Mark", db)
    assert {s for (s,) in _q(db, "SELECT source FROM person_never_merge")} == {"explicit"}


def test_a_real_s_initial_is_a_second_holder_not_a_possessive(db):
    _row("Dana", "send deck", "pocket:r1#a")
    _row("Dana Reyes", "send the brief", "pocket:r0#a")
    _row("Dana S.", "book the venue", "pocket:r3#a")
    _row("Dana's assistant", "send the invoice", "pocket:r4#a")
    keys = persons.propose(db, people=[], speakers={})["keys"]
    assert not [p for p in keys["medium"] if p["alias_key"] == "dana"]
    amb = [p for p in keys["ambiguous"] if p["alias_key"] == "dana"]
    assert amb and sorted(amb[0]["candidates"]) == ["dana reyes", "dana s"]


def test_the_propose_cli_tightens_an_existing_loose_file(db, tmp_path):
    import os
    _row("Dana", "send deck", "pocket:r1#a")
    out = str(tmp_path / "prop.json")
    open(out, "w").close()
    os.chmod(out, 0o644)
    persons.main(["propose", "--out", out])
    assert oct(os.stat(out).st_mode & 0o777) == "0o600"
