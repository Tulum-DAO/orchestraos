"""#1039 delta review on eb8706e9: an undone row that later closes leaves its spelling reading its person."""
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


def test_an_undone_row_that_closed_leaves_the_name_on_its_person(db):
    _row("Tomas Vell", "send the fleet quote", "pocket:r0#a")
    x = _row("Tomas", "send the deck", "pocket:r1#a")
    persons.apply({"keys": {"high": [{"alias_key": "tomas", "person_key": "tomas vell", "display": "Tomas Vell",
                                      "rule": "forced"}]}, "rows": {}}, ("high",), path=db, now=NOW, take_backup=False)
    assert persons.undo(x, db)
    persons.reset_cache()
    con = sqlite3.connect(db)
    with con:   # closed a month ago: refresh keeps no brief for the spelling
        con.execute("UPDATE obligations SET status='done', updated_at=? WHERE id=?", (NOW - 30 * 86400, x))
    con.close()
    briefs.refresh(now=NOW, people=[], ics="", force=True)
    assert briefs.get("Tomas", db)["person_key"] == "tomas vell"
    assert briefs.seen("Tomas", db, now=NOW + 5)["person_key"] == "tomas vell"
