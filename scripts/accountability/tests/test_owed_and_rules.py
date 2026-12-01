"""Register follow-ups (gm ruling 12-01 on #760): an "owed" direction (someone owes the owner),
exact-name matching for a bare first name, overdue reminders, and the offer rules carried over
from the closed post-call offer-first PR (promised deliverable first, "back by" never in the
past, owner-name cuts on whole words only)."""
import sqlite3
from datetime import datetime

import pytest

from accountability import card_shape, ledger

TZ = "America/Cancun"


@pytest.fixture
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    return p


def _ts(y, mo, d, h, mi=0):
    from zoneinfo import ZoneInfo
    return int(datetime(y, mo, d, h, mi, tzinfo=ZoneInfo(TZ)).timestamp())


def _rec(**kw):
    base = dict(person="Osman Khan", what="draft the API documentation", direction="promised",
                source="postcall", source_ref="call-1", ts=_ts(2026, 11, 30, 15),
                excerpt="I'll work on the API documentation", offer="want an agent to draft the API docs?",
                owning_agent="gm")
    base.update(kw)
    return ledger.record(**base)


# --- (1) owed: someone owes the owner ------------------------------------------------------

def test_owed_is_tracked_and_never_offered(db):
    r = _rec(direction="owed", what="send the signed contract", source_ref="call-1#2",
             offer="want an agent to chase it?")
    row = ledger.get(r["id"])
    assert (row["direction"], row["offer"], row["owning_agent"]) == ("owed", None, None)
    assert ledger.needing_card() == []
    assert [o["id"] for o in ledger.open_obligations()] == [r["id"]]


def test_owed_never_merges_with_the_owners_own_obligation(db):
    mine = _rec(what="send the API documentation")
    theirs = _rec(direction="owed", what="send the API documentation", source_ref="call-1#2", offer=None)
    assert theirs["attached"] is False and theirs["id"] != mine["id"]
    again = _rec(direction="owed", what="send over the API documentation", source="intake:whatsapp",
                 source_ref="wa:1", offer=None)
    assert again["attached"] is True and again["id"] == theirs["id"]


def test_an_explicit_match_id_across_directions_is_refused(db):
    mine = _rec()
    theirs = _rec(direction="owed", source_ref="call-1#2", offer=None, match_id=mine["id"])
    assert theirs["attached"] is False


def test_an_existing_register_migrates_to_owed_without_losing_rows(db):
    import os
    os.makedirs(os.path.dirname(db), mode=0o700, exist_ok=True)
    old = ledger._SCHEMA.replace("('promised','asked','owed')", "('promised','asked')")
    assert old != ledger._SCHEMA
    con = sqlite3.connect(db)
    con.executescript(old)
    con.execute("INSERT INTO obligations (id, person, person_key, what, direction, status, created_at,"
                " updated_at) VALUES ('obl_old','Cody West','cody west','send the list','promised','open',1,1)")
    con.commit()
    con.close()
    _rec(direction="owed", what="send the signed contract", offer=None)
    assert {o["id"] for o in ledger.open_obligations()} >= {"obl_old"}
    assert len(ledger.open_obligations()) == 2
    ledger.mark_reminded("obl_old")
    con = sqlite3.connect(db)
    assert con.execute("SELECT kind, last_reminded_at IS NOT NULL FROM obligations WHERE id='obl_old'").fetchone() \
        == ("work", 1)


# --- (2) a bare first name matches only the exact same name --------------------------------

def test_bare_first_name_does_not_attach_to_a_full_name(db):
    _rec(person="Chris Lee", what="review the pricing deck")
    other = _rec(person="Chris", what="review the pricing deck", source="intake:imessage", source_ref="im:9")
    assert other["attached"] is False
    assert len(ledger.open_obligations()) == 2


def test_bare_first_name_attaches_with_match_id(db):
    first = _rec(person="Chris Lee", what="review the pricing deck")
    other = _rec(person="Chris", what="review the pricing deck", source="intake:imessage", source_ref="im:9",
                 match_id=first["id"])
    assert other["attached"] is True


# --- overdue reminders (gm msg_25350174: the SAME card re-pushed; owed: the reminder is its card) --

def test_an_overdue_owed_row_is_due_its_first_reminder_card(db):
    owed = _rec(direction="owed", what="send the signed contract", source_ref="c#2", offer=None,
                by_when="2026-12-01")
    _rec(person="Cody West", what="send the list", source_ref="c#3", direction="owed", offer=None,
         by_when="next week")
    assert ledger.reminders_due(now=_ts(2026, 12, 1, 20), tz=TZ) == []          # still its own day
    due = ledger.reminders_due(now=_ts(2026, 12, 2, 9), tz=TZ)
    assert [r["id"] for r in due] == [owed["id"]] and due[0]["card_id"] is None
    ledger.mark_offered(owed["id"], "apr_rem_1")                                   # its one card
    ledger.mark_reminded(owed["id"], now=_ts(2026, 12, 2, 9))
    assert ledger.reminders_due(now=_ts(2026, 12, 3, 9), tz=TZ) == []           # not again within 3 days
    again = ledger.reminders_due(now=_ts(2026, 12, 5, 10), tz=TZ)
    assert [(r["id"], r["card_id"]) for r in again] == [(owed["id"], "apr_rem_1")]   # re-push, same card


def test_each_source_reminds_only_rows_it_found_first(db):
    a = _rec(direction="owed", offer=None, by_when="2026-12-01")
    b = _rec(person="Cody West", what="send the list", source="intake:imessage", source_ref="im:1",
             direction="owed", offer=None, by_when="2026-12-01")
    now = _ts(2026, 12, 2, 9)
    assert [r["id"] for r in ledger.reminders_due(now=now, tz=TZ, source_prefix="postcall")] == [a["id"]]
    assert [r["id"] for r in ledger.reminders_due(now=now, tz=TZ, source_prefix="intake:")] == [b["id"]]



# --- (3) offer rules carried over from the post-call offer-first PR -------------------------

def test_needing_card_ranks_promised_deliverables_first(db):
    _rec(person="Ana Ruiz", what="prep for the Thursday meeting", direction="asked", source_ref="c#1",
         offer="want an agent to prep notes?")
    _rec(person="Ben Ode", what="prep for the board call", source_ref="c#2", offer="want an agent to prep it?")
    _rec(person="Osman Khan", what="draft the API documentation", source_ref="c#3")
    assert [r["person"] for r in ledger.needing_card()] == ["Osman Khan", "Ben Ode", "Ana Ruiz"]


def test_back_by_is_never_in_the_past():
    due = _ts(2026, 12, 2, 15)
    assert card_shape.back_by(due, now=_ts(2026, 12, 1, 10), tz=TZ) == "by Wed Dec 2, 1:00 PM"
    assert card_shape.back_by(due, now=_ts(2026, 12, 2, 14), tz=TZ) == "within 2 hours"
    assert card_shape.back_by(due, now=_ts(2026, 12, 2, 13), tz=TZ) == "within 2 hours"
    assert card_shape.back_by(None, now=_ts(2026, 12, 1, 10), tz=TZ) == "within 2 hours"


def test_short_offer_cuts_owner_name_on_whole_words_only():
    names = ["Owner Name", "Owner"]
    assert card_shape.short_offer("Draft the API docs (six endpoints) for Owner by Friday", names) == \
        "Draft the API docs"
    assert card_shape.short_offer("Email Ownerly the deck", names) == "Email Ownerly the deck"
    assert card_shape.short_offer("Draft notes for Ownerly", names) == "Draft notes for Ownerly"
    assert card_shape.short_offer("(see thread)", names) == "(see thread)"
    long = card_shape.short_offer("Draft " + "word " * 40, names)
    assert len(long) <= card_shape.TITLE_OFFER_CHARS + 1 and long.endswith("…")


def test_title_prefix_check_is_on_whole_words():
    row = {"person": "Osman", "what": "x", "direction": "promised",
           "offer": "Osmani deck: want an agent to draft it?"}
    assert card_shape.offer_card(row, [], decide_by="x", tz=TZ)["question"].startswith("Osman: Osmani")


def test_owed_wording_and_reminder_card():
    row = {"id": "obl_9", "person": "Osman Khan", "what": "send the signed contract", "direction": "owed",
           "by_when": "2026-12-01"}
    c = card_shape.reminder_card(row, [], decide_by="today 18:00", tz=TZ)
    assert c["question"] == "Overdue: Osman Khan owes you send the signed contract"
    assert c["summary"].startswith("Decide by: today 18:00 · If no answer:")
    assert "you'll be reminded again in 3 days" in c["summary"] and "no second reminder" not in c["summary"]
    assert "Osman Khan owes you: send the signed contract (by 2026-12-01)" in c["summary"]
    assert not any("," in o for o in c["options"])
    mine = card_shape.reminder_card(dict(row, direction="promised", what="draft the API docs"), [],
                                    decide_by="x", tz=TZ)
    assert mine["question"] == "Overdue: draft the API docs (for Osman Khan)"


# --- codex round 1 -------------------------------------------------------------------------

def test_short_offer_keeps_an_internal_parenthetical():
    assert card_shape.short_offer("Send the draft (v2) to Chris by Friday", ["Owner"]) == \
        "Send the draft (v2) to Chris by Friday"
    assert card_shape.short_offer("Send the draft to Chris (v2)", ["Owner"]) == "Send the draft to Chris"


def test_short_offer_owner_name_ending_in_punctuation():
    assert card_shape.short_offer("Draft notes for A. by Friday", ["A."]) == "Draft notes"
    assert card_shape.short_offer("Draft notes for A.x by Friday", ["A."]) == "Draft notes for A.x by Friday"
