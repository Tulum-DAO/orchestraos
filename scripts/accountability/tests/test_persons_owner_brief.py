"""The owner's own brief (gm msg_5cbd3b0b): unattributed only-you items and prep results that came back
with no card gather under OWNER_KEY, ranked like any person; named people's rows never join it."""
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


def _row(person, what, ref, direction="asked"):
    return ledger.record(person=person, what=what, direction=direction, source="intake:whatsapp",
                         source_ref=ref, ts=NOW - 3600, now=NOW - 3600, similar=False)["id"]


def _sql(db, sql, args=()):
    con = ledger.connect(db)
    try:
        with con:
            return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _refresh():
    return briefs.refresh(now=NOW, people=[], ics="", force=True)


def test_a_prep_result_with_no_card_lands_on_the_owner_brief_as_ready(db):
    x = _row("someone (community group member)", "list one-bedroom monthly rentals", "intake:wa:1")
    ledger._set(x, status="reply_offered", result_ref="/private/options.md")
    _refresh()
    b = briefs.get(briefs.OWNER_KEY, db)
    assert b["display_name"] == "You" and [j["state"] for j in b["jobs"]] == ["ready"]
    assert briefs.OWNER_KEY in {r["person_key"] for r in briefs.ranked(5, db)}


def test_an_unattributed_only_you_item_lands_on_the_owner_brief(db):
    _refresh()   # creates person_row_class
    y = _row(ledger.UNKNOWN_PERSON, "renew the car registration", "intake:wa:2", direction="promised")
    _sql(db, "INSERT INTO person_row_class (obligation_id, only_you, source, at) VALUES (?,1,'rule',?)", (y, NOW))
    _refresh()
    b = briefs.get(briefs.OWNER_KEY, db)
    assert b is not None and [i["row_id"] for i in b["only_you"]] == [y]


def test_an_unattributed_owed_row_lands_on_the_owner_brief(db):
    w = _row("someone Dana mentioned", "send the signed lease", "postcall:c1#1", direction="owed")
    _refresh()
    b = briefs.get(briefs.OWNER_KEY, db)
    assert b is not None and [o["row_id"] for o in b["owed"]] == [w]


def test_other_unattributed_rows_stay_off_every_brief(db):
    _row("someone (community group member)", "share the vote link", "intake:wa:3")
    _refresh()
    assert briefs.get(briefs.OWNER_KEY, db) is None


def test_a_named_persons_rows_never_join_the_owner_brief(db):
    z = _row("Dana Reyes", "send the brief", "intake:wa:4")
    ledger._set(z, status="reply_offered", result_ref="/private/brief.md")
    _refresh()
    assert briefs.get(briefs.OWNER_KEY, db) is None
    assert briefs.get("Dana Reyes", db)["person_key"] == "dana reyes"
