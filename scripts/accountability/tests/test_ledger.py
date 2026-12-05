"""Commitment ledger (gm contract v2): one row per obligation across calls, messages, email.

No quota anywhere: the only noise controls are "a card only when an agent can act" and
"one card per obligation, ever" (a second source attaches). Quiet hours hold, never cap.
"""
from datetime import datetime
import time

import pytest

from accountability import ledger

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


def test_new_obligation_is_one_row(db):
    out = _rec()
    assert out["attached"] is False
    rows = ledger.open_obligations()
    assert len(rows) == 1
    r = rows[0]
    assert (r["person"], r["what"], r["direction"], r["status"]) == (
        "Osman Khan", "draft the API documentation", "promised", "open")
    assert "excerpt" not in r  # readers get the paraphrase, never the real text


def test_second_source_attaches_not_new_row(db):
    first = _rec()
    second = _rec(source="intake:whatsapp", source_ref="wa:77", what="API documentation draft",
                  person="Osman Khan", excerpt="any update on the API docs?", direction="asked")
    assert second["attached"] is True and second["id"] == first["id"]
    assert len(ledger.open_obligations()) == 1
    ev = ledger.evidence(first["id"])
    assert [e["source"] for e in ev] == ["postcall", "intake:whatsapp"]
    assert ledger.attach_log(first["id"])[0]["source_ref"] == "wa:77"  # every attach is logged


def test_explicit_match_id_attaches(db):
    first = _rec()
    second = _rec(source="intake:imessage", source_ref="im:5", what="something phrased very differently",
                  match_id=first["id"])
    assert second["attached"] is True and second["id"] == first["id"]


def _stored_person_key(oid):
    import sqlite3
    con = sqlite3.connect(ledger.db_path())
    try:
        return con.execute("SELECT person_key FROM obligations WHERE id=?", (oid,)).fetchone()[0]
    finally:
        con.close()


def test_a_placeholder_row_takes_the_real_name_on_attach(db):
    first = _rec(person="someone you mentioned", source_ref="call-ph", what="send the pricing deck",
                 offer=None, owning_agent=None)
    second = _rec(person="Dana Reyes", source="intake:whatsapp", source_ref="wa:ph",
                  what="send the pricing deck", match_id=first["id"], offer=None, owning_agent=None)
    assert second["attached"] is True and second["id"] == first["id"]
    assert ledger.get(first["id"])["person"] == "Dana Reyes"
    assert _stored_person_key(first["id"]) == ledger.person_key("Dana Reyes")


def test_a_real_name_stays_when_another_source_attaches(db):
    first = _rec(person="Dana Reyes", source_ref="call-keep", what="send the pricing deck")
    _rec(person="Alex Kim", source="intake:whatsapp", source_ref="wa:keep",
         what="the pricing deck", match_id=first["id"])
    row = ledger.get(first["id"])
    assert row["person"] == "Dana Reyes"
    assert _stored_person_key(first["id"]) == ledger.person_key("Dana Reyes")


def test_a_named_row_does_not_flip_to_a_later_source(db):
    first = _rec(person="someone you mentioned", source_ref="call-flip", what="send the pricing deck",
                 offer=None, owning_agent=None)
    _rec(person="Dana Reyes", source="intake:whatsapp", source_ref="wa:flip",
         what="send the pricing deck", match_id=first["id"], offer=None, owning_agent=None)
    _rec(person="Alex Kim", source="intake:imessage", source_ref="im:flip",
         what="pricing deck", match_id=first["id"], offer=None, owning_agent=None)
    assert ledger.get(first["id"])["person"] == "Dana Reyes"
    assert _stored_person_key(first["id"]) == ledger.person_key("Dana Reyes")


def test_unrelated_work_for_same_person_is_a_new_row(db):
    _rec()
    other = _rec(source_ref="call-3", what="book flights to Denver")
    assert other["attached"] is False
    assert len(ledger.open_obligations()) == 2


def test_different_person_is_a_different_obligation(db):
    _rec()
    other = _rec(person="Cody West", source_ref="call-2")
    assert other["attached"] is False
    assert len(ledger.open_obligations()) == 2


def test_same_evidence_twice_is_idempotent(db):
    a = _rec()
    b = _rec()
    assert a["id"] == b["id"]
    assert len(ledger.evidence(a["id"])) == 1


def test_card_only_when_an_agent_can_act(db):
    _rec(offer=None, owning_agent=None, source_ref="call-9", what="call mom back", person="Mom")
    _rec()
    due = ledger.needing_card()
    assert [r["what"] for r in due] == ["draft the API documentation"]


def test_one_card_per_obligation_ever(db):
    r = _rec()
    ledger.mark_offered(r["id"], "apr_card_1")
    assert ledger.needing_card() == []
    _rec(source="intake:whatsapp", source_ref="wa:78", person="Osman Khan", what="the API docs")
    assert ledger.needing_card() == []  # attached evidence never re-cards
    ledger.mark_declined(r["id"])
    assert ledger.needing_card() == []  # "not now" stays on the list, no second card
    assert ledger.open_obligations()[0]["status"] == "declined"


def test_each_source_files_only_rows_it_found_first(db):
    _rec()  # first seen on a call
    _rec(person="Cody West", source="intake:imessage", source_ref="im:1", what="send the list update")
    _rec(source="intake:whatsapp", source_ref="wa:79", person="Osman Khan", what="the API docs")  # attaches
    assert [r["person"] for r in ledger.needing_card(source_prefix="intake:")] == ["Cody West"]
    assert [r["person"] for r in ledger.needing_card(source_prefix="postcall")] == ["Osman Khan"]


def test_no_daily_quota(db):
    for i in range(12):
        _rec(person=f"Person {i}", source_ref=f"call-{i}", what=f"task number {i}")
    assert len(ledger.needing_card()) == 12


def test_quiet_hours_hold_not_cap():
    assert ledger.in_quiet_hours(_ts(2026, 11, 30, 22, 30), TZ)
    assert ledger.in_quiet_hours(_ts(2026, 12, 1, 7, 0), TZ)
    assert not ledger.in_quiet_hours(_ts(2026, 12, 1, 7, 30), TZ)
    assert not ledger.in_quiet_hours(_ts(2026, 12, 1, 14, 0), TZ)


def test_lifecycle_handed_delivered_done(db):
    r = _rec()
    ledger.mark_offered(r["id"], "apr_card_1")
    assert ledger.by_card("apr_card_1")["id"] == r["id"]
    ledger.mark_handed(r["id"])
    ledger.mark_delivered(r["id"], "apr_result_1", result_ref="docs/api.md")
    assert ledger.by_card("apr_result_1")["id"] == r["id"]
    assert ledger.get(r["id"])["status"] == "delivered"
    ledger.mark_reply_offered(r["id"])
    assert ledger.open_obligations()[0]["status"] == "reply_offered"  # still on the list
    ledger.mark_done(r["id"])
    assert ledger.open_obligations() == []


def test_db_file_is_private(db):
    import os
    import stat
    _rec()
    assert stat.S_IMODE(os.stat(db).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(os.path.dirname(db)).st_mode) == 0o700


def test_kind_is_recorded_and_grouped(db):
    _rec()
    _rec(person="Mom", source="intake:imessage", source_ref="im:2", what="send Aunt Carolyn a birthday note",
         kind="personal", offer=None, owning_agent=None)
    kinds = {r["person"]: r["kind"] for r in ledger.open_obligations()}
    assert kinds == {"Osman Khan": "work", "Mom": "personal"}
    u = ledger.render_update(now=_ts(2026, 12, 1, 9), tz=TZ)
    assert u.index("Work (1)") < u.index("Personal (1)")
    assert "excerpt" not in u and "I'll work on" not in u  # paraphrases only


def test_overdue_reminder_same_card_every_three_days(db):
    r = _rec(by_when="2026-12-02")
    assert ledger.reminders_due(now=_ts(2026, 12, 3, 9), tz=TZ) == []  # never carded: nothing to re-push
    ledger.mark_offered(r["id"], "apr_card_1")
    assert ledger.reminders_due(now=_ts(2026, 12, 2, 9), tz=TZ) == []  # due today is not overdue
    due = ledger.reminders_due(now=_ts(2026, 12, 3, 9), tz=TZ)
    assert [d["card_id"] for d in due] == ["apr_card_1"]
    ledger.mark_reminded(r["id"], now=_ts(2026, 12, 3, 9))
    assert ledger.reminders_due(now=_ts(2026, 12, 5, 9), tz=TZ) == []   # < 3 days later
    assert ledger.reminders_due(now=_ts(2026, 12, 6, 9), tz=TZ)         # 3 days later
    ledger.mark_handed(r["id"])
    assert ledger.reminders_due(now=_ts(2026, 12, 9, 9), tz=TZ) == []   # agent's move, not his
    u = ledger.render_update(now=_ts(2026, 12, 9, 9), tz=TZ)
    assert "OVERDUE" in u


def test_overdue_reply_offered_repushes_the_result_card(db):
    # Finished work with a reply waiting on the owner to send it is still the owner's move: an
    # overdue row re-pushes its RESULT card (the one holding the reply), same 3-day cadence.
    r = _rec(by_when="2026-12-02")
    ledger.mark_offered(r["id"], "apr_offer_1")
    ledger.mark_handed(r["id"])
    ledger.mark_delivered(r["id"], "apr_result_1")
    assert ledger.reminders_due(now=_ts(2026, 12, 3, 9), tz=TZ, include_results=True) == []  # no reply yet
    ledger.mark_reply_offered(r["id"])
    assert ledger.reminders_due(now=_ts(2026, 12, 3, 9), tz=TZ) == []  # opt-in: only the result card's author
    due = ledger.reminders_due(now=_ts(2026, 12, 3, 9), tz=TZ, include_results=True)
    assert [(d["id"], d["remind_card"]) for d in due] == [(r["id"], "apr_result_1")]
    assert due[0]["card_id"] == "apr_offer_1"                         # the row itself is unchanged
    ledger.mark_reminded(r["id"], now=_ts(2026, 12, 3, 9))
    assert ledger.reminders_due(now=_ts(2026, 12, 5, 9), tz=TZ, include_results=True) == []  # < 3 days
    assert ledger.reminders_due(now=_ts(2026, 12, 6, 9), tz=TZ, include_results=True)        # 3 days later
    ledger.mark_done(r["id"])
    assert ledger.reminders_due(now=_ts(2026, 12, 9, 9), tz=TZ, include_results=True) == []  # sent


def test_offered_row_reminds_its_offer_card(db):
    r = _rec(by_when="2026-12-02")
    ledger.mark_offered(r["id"], "apr_offer_1")
    due = ledger.reminders_due(now=_ts(2026, 12, 3, 9), tz=TZ)
    assert [d["remind_card"] for d in due] == ["apr_offer_1"]


def test_later_due_clears_last_reminded_and_leaves_reminders(db):
    r = _rec(by_when="2026-12-02")
    ledger.mark_offered(r["id"], "apr_card_1")
    reminded = _ts(2026, 12, 3, 9)
    ledger.mark_reminded(r["id"], now=reminded)
    moved = _ts(2026, 12, 4, 9)
    assert ledger.update_due(r["id"], "2026-12-10", now=moved) is True
    row = ledger.get(r["id"])
    assert row["by_when"] == "2026-12-10"
    assert row["last_reminded_at"] is None
    assert row["updated_at"] == moved
    # The day before the new date the row is not overdue, so it is not due a reminder.
    assert ledger.reminders_due(now=_ts(2026, 12, 9, 9), tz=TZ) == []


def test_earlier_due_keeps_last_reminded(db):
    r = _rec(by_when="2026-12-10")
    ledger.mark_offered(r["id"], "apr_card_1")
    reminded = _ts(2026, 12, 11, 9)
    ledger.mark_reminded(r["id"], now=reminded)
    moved = _ts(2026, 12, 12, 9)
    assert ledger.update_due(r["id"], "2026-12-04", now=moved) is True
    row = ledger.get(r["id"])
    assert row["by_when"] == "2026-12-04"
    assert row["last_reminded_at"] == reminded
    assert row["updated_at"] == moved


def test_done_row_is_refused(db):
    r = _rec(by_when="2026-12-02")
    ledger.mark_done(r["id"])
    before = ledger.get(r["id"])
    ev = ledger.evidence(r["id"])
    assert ledger.update_due(r["id"], "2026-12-20", evidence="rescheduled") is False
    after = ledger.get(r["id"])
    assert after["by_when"] == before["by_when"]
    assert after["updated_at"] == before["updated_at"]
    assert after["status"] == "done"
    assert ledger.evidence(r["id"]) == ev


def test_dropped_or_missing_row_is_refused(db):
    r = _rec(by_when="2026-12-02")
    ledger.mark_dropped(r["id"])
    before = ledger.get(r["id"])
    ev = ledger.evidence(r["id"])
    assert ledger.update_due(r["id"], "2026-12-20") is False
    after = ledger.get(r["id"])
    assert after["by_when"] == before["by_when"]
    assert after["updated_at"] == before["updated_at"]
    assert ledger.evidence(r["id"]) == ev
    assert ledger.update_due("obl_missing", "2026-12-20") is False


def test_bad_date_raises(db):
    r = _rec(by_when="2026-12-02")
    before = ledger.get(r["id"])
    for bad in ("next week", "2026-13-01", "2026-12-2", ""):
        with pytest.raises(ValueError):
            ledger.update_due(r["id"], bad)
    after = ledger.get(r["id"])
    assert after["by_when"] == before["by_when"]
    assert after["updated_at"] == before["updated_at"]


def test_same_due_date_is_a_no_op(db):
    r = _rec(by_when="2026-12-02")
    before = ledger.get(r["id"])
    ev = ledger.evidence(r["id"])
    assert ledger.update_due(r["id"], "2026-12-02", evidence="rescheduled",
                             now=before["updated_at"] + 50) is False
    after = ledger.get(r["id"])
    assert after["by_when"] == "2026-12-02"
    assert after["updated_at"] == before["updated_at"]
    assert after["last_reminded_at"] == before["last_reminded_at"]
    assert ledger.evidence(r["id"]) == ev


def test_due_change_appends_follow_up_evidence(db):
    r = _rec(by_when="2026-12-02")
    moved = _ts(2026, 12, 4, 9)
    assert ledger.update_due(r["id"], "2026-12-09", evidence="rescheduled", now=moved) is True
    ev = ledger.evidence(r["id"])
    assert len(ev) == 2
    assert ev[1]["excerpt"] == "rescheduled"
    assert ev[1]["source"] == "due"
    log = ledger.attach_log(r["id"])
    assert len(log) == 1
    assert log[0]["source"] == "due"
    assert log[0]["method"] == "explicit"
    assert log[0]["source_ref"] == ev[1]["source_ref"]


def test_old_file_migrates(tmp_path, monkeypatch):
    import sqlite3
    p = str(tmp_path / "old" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    ledger.connect().close()
    con = sqlite3.connect(p)
    con.execute("ALTER TABLE obligations DROP COLUMN kind")
    con.execute("ALTER TABLE obligations DROP COLUMN last_reminded_at")
    con.commit(); con.close()
    _rec()
    assert ledger.open_obligations()[0]["kind"] == "work"


def test_follow_up_after_delivery_attaches_to_the_finished_row(db):
    # Shaw 2026-12-01: a contact's follow-up message became a SECOND row and a second offer card
    # for work already delivered. A same-thing sighting soon after delivery joins that row.
    first = _rec(what="Suggest worthwhile events or conferences happening in January",
                 person="Dana Reyes", source="intake:imessage", source_ref="im:1")
    ledger.mark_offered(first["id"], "apr_1"); ledger.mark_handed(first["id"])
    ledger.mark_delivered(first["id"], "apr_2")
    again = _rec(what="Suggest worthwhile events or conferences in January",
                 person="Dana Reyes", source="intake:imessage", source_ref="im:2",
                 ts=_ts(2026, 11, 30, 16))
    assert again["id"] == first["id"] and again["attached"] is True
    assert not ledger.needing_card()


def test_same_ask_long_after_it_was_done_is_new(db):
    first = _rec(source_ref="call-1", ts=_ts(2026, 10, 1, 10), now=_ts(2026, 10, 1, 10))
    ledger.mark_done(first["id"])
    later = _rec(source_ref="call-9", ts=_ts(2026, 11, 30, 10), now=_ts(2026, 11, 30, 10))
    assert later["id"] != first["id"]


def test_duplicate_offer_is_found_and_merged_into_the_handled_row(db):
    a = _rec(what="Suggest worthwhile events or conferences happening in January",
             person="Dana Reyes", source_ref="im:1")
    ledger.mark_offered(a["id"], "apr_1"); ledger.mark_handed(a["id"])
    # a duplicate that slipped in before the follow-up rule (or via another source)
    con = ledger.connect()
    with con:
        con.execute("INSERT INTO obligations (id, person, person_key, what, direction, kind,"
                    " owning_agent, offer, status, card_id, created_at, updated_at) VALUES"
                    " ('obl_dup','Dana Reyes','dana reyes','Suggest worthwhile events or"
                    " conferences in January','promised','work','gm','research?','offered','apr_9',9999999999,9999999999)")
        con.execute("INSERT INTO evidence (obligation_id, source, source_ref, sender, label, ts,"
                    " excerpt, added_at) VALUES ('obl_dup','intake:imessage','im:2','Dana',NULL,?,'x',1)",
                    (_ts(2026, 11, 30, 16),))
    con.close()
    pairs = ledger.duplicate_offers()
    assert pairs == [{"dup": "obl_dup", "into": a["id"], "card_id": "apr_9"}]
    ledger.merge("obl_dup", a["id"])
    assert ledger.get("obl_dup")["status"] == "dropped"
    assert {e["source_ref"] for e in ledger.evidence(a["id"])} == {"im:1", "im:2"}
    assert ledger.duplicate_offers() == []


def test_follow_up_window_does_not_slide_with_absorbed_sightings(db):
    # A delivered row absorbs a restatement inside 14 days, but those absorbed sightings never
    # extend its window: a weekly ask six weeks on is new work, not one more follow-up.
    day = 86400
    t0 = _ts(2026, 12, 1, 9)
    r = ledger.record(person="Dana Reyes", what="send the weekly numbers to the board",
                      direction="promised", source="postcall", source_ref="c:0", ts=t0)
    ledger.mark_delivered(r["id"], "apr_res_1")
    ids = [ledger.record(person="Dana Reyes", what="send the weekly numbers to the board",
                         direction="promised", source="postcall", source_ref=f"c:{i}",
                         ts=t0 + i * 7 * day)["id"] for i in range(1, 5)]   # weekly restatements
    assert ids[:2] == [r["id"], r["id"]]       # days 7 and 14: follow-ups on the delivered work
    assert ids[2] != r["id"]                   # day 21: past the window, a new obligation
    assert ids[3] == ids[2]                    # day 28 joins that new open row, not the old one
    assert ledger.needing_card() or ledger.get(ids[2])["status"] == "open"
    assert ledger.get(r["id"])["status"] == "delivered"


def test_done_row_never_absorbs_a_new_sighting(db):
    t0 = _ts(2026, 12, 1, 9)
    r = ledger.record(person="Dana Reyes", what="send the board deck", direction="promised",
                      source="postcall", source_ref="c:0", ts=t0)
    ledger.mark_done(r["id"])
    out = ledger.record(person="Dana Reyes", what="send the board deck", direction="promised",
                        source="postcall", source_ref="c:1", ts=t0 + 86400)
    assert out["attached"] is False and out["id"] != r["id"]


def test_sighting_without_ts_still_joins_recent_finished_work(db):
    r = ledger.record(person="Dana Reyes", what="send the board deck", direction="promised",
                      source="postcall", source_ref="c:0", ts=int(time.time()))
    ledger.mark_delivered(r["id"], "apr_res_1")
    out = ledger.record(person="Dana Reyes", what="send the board deck", direction="promised",
                        source="postcall", source_ref="c:1", ts=None)
    assert out["attached"] is True and out["id"] == r["id"]
