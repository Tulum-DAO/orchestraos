"""Commitment ledger (gm contract v2): one row per obligation across calls, messages, email.

No quota anywhere: the only noise controls are "a card only when an agent can act" and
"one card per obligation, ever" (a second source attaches). Quiet hours hold, never cap.
"""
from datetime import datetime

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
    # Shaw 2026-12-01: Sanjay's follow-up message became a SECOND row and a second offer card
    # for work already delivered. A same-thing sighting soon after delivery joins that row.
    first = _rec(what="Suggest worthwhile events or conferences happening in January",
                 person="Sanjay Bhatia", source="intake:imessage", source_ref="im:1")
    ledger.mark_offered(first["id"], "apr_1"); ledger.mark_handed(first["id"])
    ledger.mark_delivered(first["id"], "apr_2")
    again = _rec(what="Suggest worthwhile events or conferences in January",
                 person="Sanjay Bhatia", source="intake:imessage", source_ref="im:2",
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
             person="Sanjay Bhatia", source_ref="im:1")
    ledger.mark_offered(a["id"], "apr_1"); ledger.mark_handed(a["id"])
    # a duplicate that slipped in before the follow-up rule (or via another source)
    con = ledger.connect()
    with con:
        con.execute("INSERT INTO obligations (id, person, person_key, what, direction, kind,"
                    " owning_agent, offer, status, card_id, created_at, updated_at) VALUES"
                    " ('obl_dup','Sanjay Bhatia','sanjay bhatia','Suggest worthwhile events or"
                    " conferences in January','promised','work','gm','research?','offered','apr_9',9999999999,9999999999)")
        con.execute("INSERT INTO evidence (obligation_id, source, source_ref, sender, label, ts,"
                    " excerpt, added_at) VALUES ('obl_dup','intake:imessage','im:2','Sanjay',NULL,?,'x',1)",
                    (_ts(2026, 11, 30, 16),))
    con.close()
    pairs = ledger.duplicate_offers()
    assert pairs == [{"dup": "obl_dup", "into": a["id"], "card_id": "apr_9"}]
    ledger.merge("obl_dup", a["id"])
    assert ledger.get("obl_dup")["status"] == "dropped"
    assert {e["source_ref"] for e in ledger.evidence(a["id"])} == {"im:1", "im:2"}
    assert ledger.duplicate_offers() == []
