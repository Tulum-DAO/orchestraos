"""#1039 delta review (adversarial): a spelling that just became an alias reads its person before the next
refresh, possessives are keyed by the written name, and never_merge refuses one spelling twice."""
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


def _alias(db, a, k, display):
    persons.apply({"keys": {"high": [{"alias_key": a, "person_key": k, "display": display, "rule": "forced"}]},
                   "rows": {}}, ("high",), path=db, now=NOW, take_backup=False)
    persons.reset_cache()


def test_a_new_alias_reads_its_person_before_the_next_refresh(db):
    _row("Dana", "send deck", "pocket:r1#a")
    _row("Dana Reyes", "send the brief", "pocket:r0#a")
    briefs.refresh(now=NOW, people=[], ics="", force=True)
    _alias(db, "dana", "dana reyes", "Dana Reyes")
    assert briefs.get("Dana", db)["person_key"] == "dana reyes"
    assert [b["person_key"] for b in briefs.ranked(5, db)] == ["dana reyes"]


def test_a_possessive_sighting_does_not_hide_the_person_it_landed_on(db):
    _row("Dana Ruiz", "send deck", "pocket:r1#a")
    _row("Dana Tesso", "book the venue", "pocket:r2#a")
    _row("Dana", "call back", "pocket:r3#a")
    _alias(db, "dana s", "dana tesso", "Dana Tesso")
    con = sqlite3.connect(db)
    with con:   # a sighting written "Dana's" that the alias folded onto Dana Tesso
        con.execute("UPDATE obligations SET person=? WHERE person='Dana Tesso'", ("Dana's",))
    con.close()
    keys = persons.propose(db, people=[], speakers={})["keys"]
    assert not [p for p in keys["medium"] if p["alias_key"] == "dana"]
    amb = [p for p in keys["ambiguous"] if p["alias_key"] == "dana"]
    assert amb and sorted(amb[0]["candidates"]) == ["dana ruiz", "dana tesso"]


def test_tapping_an_undone_row_stamps_its_own_brief(db):
    _row("Tomas Vell", "send the fleet quote", "pocket:r0#a")
    x = _row("Tomas", "send the deck", "pocket:r1#a")
    _alias(db, "tomas", "tomas vell", "Tomas Vell")
    assert persons.undo(x, db)
    persons.reset_cache()
    briefs.refresh(now=NOW, people=[], ics="", force=True)
    b = briefs.seen("Tomas", db, now=NOW + 5)
    assert b["person_key"] == "tomas" and b["last_seen_by_shaw_at"] == NOW + 5
    assert briefs.get("Tomas Vell", db)["last_seen_by_shaw_at"] is None


def test_never_merge_refuses_one_spelling(db):
    with pytest.raises(ValueError):
        persons.never_merge("Dana Reyes", "dana reyes!", db)
