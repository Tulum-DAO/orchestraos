"""Brief wording (gm msg_5004ff74): the owner reads "your call", never his own name in the third person;
"tomorrow" is pinned to the date it meant, at record time for new rows and at render for stored ones.
Names come from fictional_names.txt; the owner is "Pat Owner"."""
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from accountability import briefs, ledger, persons, wording

TZ = "America/New_York"
DEC9 = int(datetime(2026, 12, 9, 15, 0, tzinfo=ZoneInfo(TZ)).timestamp())    # Wed Dec 9, 3 pm
NOW = int(datetime(2027, 1, 1, 12, 0, tzinfo=ZoneInfo(TZ)).timestamp())
PEOPLE = [{"id": "p_dana", "name": "Dana Reyes", "aliases": ["Dana"], "relationship": "client"}]


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_TZ", TZ)
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner,Pat")
    persons.reset_cache()
    yield p
    persons.reset_cache()


# --- second person --------------------------------------------------------------------------------

@pytest.mark.parametrize("src,want", [
    ("Dana will take Pat's call at 10:30 a.m. Eastern", "Dana will take your call at 10:30 a.m. Eastern"),
    ("Dana will take Pat Owner’s call", "Dana will take your call"),
    ("Pat is meeting Dana", "You are meeting Dana"),
    ("Pat Owner has the contract", "You have the contract"),
    ("Send Pat the deck", "Send you the deck"),
    ("Patricia sends the plan", "Patricia sends the plan"),          # a longer name is not the owner
    ("Dana sends the plan", "Dana sends the plan"),
])
def test_owner_name_reads_as_you(src, want):
    assert wording.second_person(src) == want


def test_no_owner_names_leaves_text(monkeypatch):
    monkeypatch.delenv("OWNER_NAMES")
    assert wording.second_person("Dana will take Pat's call") == "Dana will take Pat's call"


# --- relative days --------------------------------------------------------------------------------

@pytest.mark.parametrize("src,want,day", [
    ("Call Dana tomorrow morning at 10:30", "Call Dana Thu Dec 10 morning at 10:30", "2026-12-10"),
    ("Send the deck today", "Send the deck Wed Dec 9", "2026-12-09"),
    ("Send it tonight", "Send it Wed Dec 9 evening", "2026-12-09"),
    ("Finish what Dana asked this morning", "Finish what Dana asked Wed Dec 9 morning", "2026-12-09"),
    ("Reply to the note from yesterday", "Reply to the note from Tue Dec 8", "2026-12-08"),
    ("Tomorrow: send the plan", "Thu Dec 10: send the plan", "2026-12-10"),
])
def test_relative_words_pinned_to_the_sighting_day(src, want, day):
    assert wording.absolutize(src, DEC9, TZ) == (want, day)


def test_no_relative_word_or_no_anchor_is_unchanged():
    assert wording.absolutize("Send the deck Friday", DEC9, TZ) == ("Send the deck Friday", None)
    assert wording.absolutize("Send the deck tomorrow", None, TZ) == ("Send the deck tomorrow", None)
    assert wording.absolutize("Todays list", DEC9, TZ) == ("Todays list", None)       # whole words only


# --- record pins it (new rows) --------------------------------------------------------------------

def test_record_pins_tomorrow_and_fills_by_when(db):
    oid = ledger.record(person="Dana Reyes", what="Call Dana tomorrow morning at 10:30", direction="promised",
                        source="intake:whatsapp", source_ref="wa:1", ts=DEC9, now=DEC9)["id"]
    row = ledger.get(oid, db)
    assert row["what"] == "Call Dana Thu Dec 10 morning at 10:30"
    assert row["by_when"] == "2026-12-10"


def test_record_keeps_a_callers_by_when(db):
    oid = ledger.record(person="Dana Reyes", what="Send it tomorrow", direction="promised", by_when="2026-12-12",
                        source="intake:whatsapp", source_ref="wa:2", ts=DEC9, now=DEC9)["id"]
    assert ledger.get(oid, db)["by_when"] == "2026-12-12"


# --- the brief renders both (stored rows) ---------------------------------------------------------

def _stored(db, what, direction, ref):
    """A row stored before record() pinned words: written straight into the table."""
    oid = ledger.record(person="Dana Reyes", what="placeholder " + ref, direction=direction,
                        source="postcall", source_ref=ref, ts=DEC9, now=DEC9, similar=False)["id"]
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE obligations SET what=?, by_when=NULL WHERE id=?", (what, oid))
    con.close()
    return oid


def test_brief_lines_say_your_and_carry_the_pinned_date(db):
    owed = _stored(db, "Dana will take Pat's call at 10:30 a.m. Eastern", "owed", "pocket:w1#a")
    mine = _stored(db, "Call Dana tomorrow morning at 10:30 before the 11 a.m.", "promised", "pocket:w1#b")
    briefs.refresh(NOW, db, people=PEOPLE, ics="", force=True)
    b = briefs.get("dana reyes", db)
    texts = [i["what"] for i in b["owed"] + b["only_you"]] + [j["deliverable"] for j in b["jobs"]]
    blob = " | ".join(texts + [b["headline"], b["why"]] + [e["label"] for e in b["recent"]])
    assert "Pat" not in blob
    assert "tomorrow" not in blob.lower()
    assert "Dana will take your call at 10:30 a.m. Eastern" in texts
    assert any("Thu Dec 10 morning at 10:30" in t for t in texts)
    # the register itself is untouched by rendering
    assert ledger.get(owed, db)["what"] == "Dana will take Pat's call at 10:30 a.m. Eastern"
    assert "tomorrow" in ledger.get(mine, db)["what"]


def test_tray_titles_say_your_and_carry_the_pinned_date(db):
    from accountability import stakes
    oid = _stored(db, "Get the team to fill out Pat's form tomorrow", "owed", "pocket:w2#a")
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE obligations SET created_at=? WHERE id=?", (DEC9, oid))
    con.close()
    item = stakes._contract_item(dict(ledger.get(oid, db), top_today=False), {}, NOW)
    assert item["title"] == "Get the team to fill out your form Thu Dec 10"
