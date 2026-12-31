"""stakes: relationship tiers, due inference (spec rule order), the day's top row, the tray feed."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from accountability import ledger, stakes

ET = ZoneInfo("America/New_York")


def ts(y, mo, d, h=0, mi=0):
    return int(datetime(y, mo, d, h, mi, tzinfo=ET).timestamp())


NOW = ts(2026, 12, 31, 9)      # Thursday 9 am ET


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_TZ", "America/New_York")
    return p


def _row(**kw):
    base = dict(person="Dana Reyes", what="send the pricing sheet", direction="asked",
                source="intake:whatsapp", source_ref=f"wa:{kw.get('what', 'x')}", ts=NOW - 3600)
    base.update(kw)
    return ledger.record(**base)["id"]


# --- relationship ---

PEOPLE = [{"name": "Dana Reyes", "aliases": ["Dana"], "relationship": "client_contact"},
          {"name": "Sam Ortiz", "aliases": [], "relationship": "contact"}]


def test_people_db_tag_maps_to_the_spec_tier():
    assert stakes.relationship_for("Dana", "work", PEOPLE) == {"relationship": "client", "source": "people_db"}


def test_untagged_person_is_classified_once_and_cached(db):
    calls = []

    def classify(name):
        calls.append(name)
        return "prospect"

    con = stakes.connect(db)
    a = stakes.relationship_for("Sam Ortiz", "work", PEOPLE, con=con, classify=classify, now=NOW)
    b = stakes.relationship_for("Sam Ortiz", "work", PEOPLE, con=con, classify=classify, now=NOW)
    assert a == b == {"relationship": "prospect", "source": "model"}
    assert calls == ["Sam Ortiz"]


def test_personal_row_without_a_tag_is_personal_and_never_asks_the_model():
    got = stakes.relationship_for("Mom", "personal", [], classify=lambda n: pytest.fail("asked"))
    assert got["relationship"] == "personal"


# --- due inference: first rule that applies ---

def test_a_named_date_wins_over_everything():
    d = stakes.infer_due({"by_when": "2026-12-31", "direction": "asked"}, relationship="client",
                         seen=NOW, now=NOW, meeting={"start": NOW + 3600}, nudge=True)
    assert d["due_source"] == "named_date"
    assert d["due_at"] == ts(2026, 12, 31, 18)
    assert "they named the date" in d["due_why"]


def test_a_date_shaw_promised_says_so():
    d = stakes.infer_due({"by_when": "2027-01-01", "direction": "promised"}, relationship="client",
                         seen=NOW, now=NOW)
    assert d["due_source"] == "shaw_promise"
    assert d["due_why"].startswith("client · due tomorrow 6 pm · you promised")


def test_before_the_next_meeting_minus_prep():
    d = stakes.infer_due({"direction": "asked"}, relationship="prospect", seen=NOW, now=NOW,
                         meeting={"start": ts(2026, 12, 31, 15)})
    assert d["due_source"] == "before_meeting"
    assert d["due_at"] == ts(2026, 12, 31, 13)
    assert "before your 3 pm meeting" in d["due_why"]


def test_a_nudge_is_due_now():
    d = stakes.infer_due({"direction": "asked"}, relationship="partner", seen=NOW - 7200, now=NOW, nudge=True)
    assert d["due_source"] == "nudge" and d["due_at"] <= NOW


def test_client_default_same_business_day_or_next_morning():
    morning = stakes.infer_due({"direction": "asked"}, relationship="client", seen=NOW, now=NOW)
    assert morning["due_at"] == ts(2026, 12, 31, 18)
    late = stakes.infer_due({"direction": "asked"}, relationship="client", seen=ts(2026, 12, 31, 16), now=NOW)
    assert late["due_at"] == ts(2027, 1, 1, 10)          # Friday 10 am
    friday_late = stakes.infer_due({"direction": "asked"}, relationship="client",
                                   seen=ts(2027, 1, 1, 17), now=NOW)
    assert friday_late["due_at"] == ts(2027, 1, 4, 10)   # Monday 10 am


def test_relationship_defaults_by_tier():
    for rel, hours in (("prospect", 24), ("partner", 48), ("personal", 72)):
        d = stakes.infer_due({"direction": "asked"}, relationship=rel, seen=NOW, now=NOW)
        assert d["due_at"] == NOW + hours * 3600, rel
        assert d["due_source"] == "relationship_default"


def test_reply_history_pulls_the_default_but_never_past_2x():
    fast = stakes.infer_due({"direction": "asked"}, relationship="partner", seen=NOW, now=NOW, reply_hours=1)
    assert fast["due_at"] == NOW + 24 * 3600          # 48 h default, halved at most
    slow = stakes.infer_due({"direction": "asked"}, relationship="partner", seen=NOW, now=NOW, reply_hours=500)
    assert slow["due_at"] == NOW + 96 * 3600
    assert "your usual reply time" in slow["due_why"]


def test_fyi_has_no_due_time():
    d = stakes.infer_due({"by_when": "2026-12-31"}, relationship="vendor", seen=NOW, now=NOW, fyi=True)
    assert d["due_at"] is None and d["due_source"] == "none"


# --- calendar ---

ICS = """BEGIN:VCALENDAR
BEGIN:VEVENT
DTSTART;TZID=America/New_York:20261231T150000
SUMMARY:Intro call
ATTENDEE;CN=Dana Reyes:mailto:dana@example.com
END:VEVENT
BEGIN:VEVENT
DTSTART;TZID=America/New_York:20261231T120000
RRULE:FREQ=WEEKLY
SUMMARY:Weekly with Dana Reyes
END:VEVENT
BEGIN:VEVENT
DTSTART;TZID=America/New_York:20261201T100000
SUMMARY:Old call with Dana Reyes
END:VEVENT
END:VCALENDAR
"""


def test_next_one_off_meeting_with_the_person():
    evs = stakes.meetings(ICS, now=NOW)
    m = stakes.next_meeting_with("Dana Reyes", evs)
    assert m and m["start"] == ts(2026, 12, 31, 15)
    assert stakes.next_meeting_with("Sam Ortiz", evs) is None
    assert stakes.next_meeting_with(ledger.UNKNOWN_PERSON, evs) is None


# --- feed + top row ---

def test_feed_has_due_today_and_top_row_but_never_fyi(db):
    a = _row(what="send the pricing sheet")
    b = _row(what="share the deck next week", person="Sam Ortiz")
    c = _row(what="receipt from the hotel", person="Hotel")
    stakes.put(a, relationship="client", due_at=ts(2026, 12, 31, 18), due_source="relationship_default",
               due_why="client · due 6 pm", now=NOW)
    stakes.put(b, relationship="prospect", due_at=ts(2027, 1, 5, 18), due_source="named_date", now=NOW)
    stakes.put(c, fyi=1, now=NOW)
    ids = [r["id"] for r in stakes.tray_feed(NOW)]
    assert ids == [a]
    assert [r["id"] for r in stakes.tray_feed(NOW, horizon="all")] == [a, b]


def test_top_row_is_picked_once_a_day_and_leads_the_feed(db):
    a = _row(what="send the pricing sheet")
    b = _row(what="wire the deposit", person="Sam Ortiz", direction="promised")
    stakes.put(a, relationship="vendor", due_at=ts(2027, 1, 3, 18), due_source="named_date", now=NOW)
    stakes.put(b, relationship="client", money_amount=5000, money_currency="USD",
               due_at=ts(2027, 1, 2, 18), due_source="shaw_promise", now=NOW)
    assert stakes.pick_top_today(NOW) == [b, a]
    assert stakes.pick_top_today(NOW + 600) == [b, a]   # idempotent within the day
    feed = stakes.tray_feed(NOW)
    assert feed[0]["id"] == b and feed[0]["top_today"] is True
    ledger.mark_done(b)
    assert b not in [r["id"] for r in stakes.tray_feed(NOW)]
    assert stakes.pick_top_today(NOW + 900) == [a]      # same day: the done one drops, no refill
    assert stakes.pick_top_today(NOW + 86400) == [a]    # next morning: a new pick, done one gone


def test_put_refuses_unknown_fields_and_sources(db):
    oid = _row()
    with pytest.raises(ValueError):
        stakes.put(oid, colour="red")
    with pytest.raises(ValueError):
        stakes.put(oid, due_source="vibes")


def test_refresh_fills_relationship_and_due_for_live_rows(db):
    a = _row(what="send the pricing sheet", ts=NOW - 3600)
    b = _row(what="share the deck", person="Sam Ortiz", ts=NOW - 3600, by_when="2027-01-02")
    done = _row(what="old thing", person="Old Pal")
    ledger.mark_done(done)
    counts = stakes.refresh(NOW, people=PEOPLE, ics_text=ICS, classify=lambda n: "partner")
    assert counts == {"before_meeting": 1, "named_date": 1}
    sa, sb = stakes.get(a), stakes.get(b)
    assert (sa["relationship"], sa["relationship_source"], sa["due_source"]) == ("client", "people_db", "before_meeting")
    assert (sb["relationship"], sb["relationship_source"]) == ("partner", "model")
    assert stakes.get(done) is None


def test_refresh_keeps_extraction_flags(db):
    a = _row(what="receipt", person="Sam Ortiz")
    stakes.put(a, fyi=1, money_amount=40.0, now=NOW)
    stakes.refresh(NOW, people=PEOPLE, ics_text="", classify=lambda n: "vendor")
    s = stakes.get(a)
    assert s["fyi"] == 1 and s["money_amount"] == 40.0 and s["due_source"] == "none"


def test_today_feed_skips_stale_backlog_agent_rows_and_not_now(db):
    fresh = _row(what="send the pricing sheet")
    stale = _row(what="ancient ask", person="Sam Ortiz")
    handed = _row(what="build the audience", person="Pat Lee")
    parked = _row(what="research scooters", person="Lee Park")
    for oid in (fresh, stale, handed, parked):
        stakes.put(oid, relationship="client", due_source="relationship_default", now=NOW,
                   due_at=NOW - 8 * 86400 if oid == stale else ts(2026, 12, 31, 18))
    ledger.mark_handed(handed)
    ledger.mark_declined(parked)
    assert [r["id"] for r in stakes.tray_feed(NOW)] == [fresh]
    lanes = {r["id"]: (r["lane"], r["stale"]) for r in stakes.tray_feed(NOW, horizon="all")}
    assert lanes[handed] == ("agent", False) and lanes[parked] == ("parked", False)
    assert lanes[stale] == ("yours", True)
    assert stakes.pick_top_today(NOW) == [fresh]        # a stale row is never one of the day's top


def test_top_today_is_up_to_three(db):
    ids = [_row(what=f"task number {i}", person=f"Person {i}") for i in range(5)]
    for i, oid in enumerate(ids):
        stakes.put(oid, relationship="client" if i == 4 else "other", due_source="named_date",
                   due_at=ts(2027, 1, 1, 18), now=NOW)
    top = stakes.pick_top_today(NOW)
    assert len(top) == 3 and top[0] == ids[4]


def test_contract_feed_uses_the_builders_names(db):
    a = _row(what="send the pricing sheet", direction="promised",
             offer="want pm-dana to send it?", owning_agent="pm-dana")
    h = _row(what="build the audience", person="Pat Lee")
    stakes.put(a, relationship="client", money_amount=1200.0, money_currency="USD", blocked="person",
               blocked_note="Dana waits on it", due_at=ts(2026, 12, 31, 18), due_source="shaw_promise",
               due_why="client · due 6 pm · you promised", now=NOW)
    stakes.put(h, relationship="other", due_at=ts(2026, 12, 31, 18), due_source="named_date", now=NOW)
    ledger.mark_handed(h)
    people = [{"id": "p_dana", "name": "Dana Reyes", "aliases": [], "relationship": "client"}]
    items = stakes.contract_feed(NOW, people=people)
    assert [i["id"] for i in items] == [a]
    i = items[0]
    assert i["title"] == "send the pricing sheet" and i["person_id"] == "p_dana"
    assert i["promised_by"] == "shaw" and i["due_source"] == "promised"
    assert i["due_at"] == "2026-12-31T23:00:00Z" and i["status"] == "open" and i["fyi"] is False
    assert i["agent_offer"] == {"agent": "pm-dana", "label": "want pm-dana to send it?"}
    assert i["blocked"] == {"who": "person", "note": "Dana waits on it"}
    assert i["created_at"].endswith("Z") and i["top_today"] is None


def test_tray_done_writes_back_to_the_register(db):
    a = _row()
    assert stakes.tray_done(a) is True
    assert ledger.get(a)["status"] == "done"
    assert stakes.tray_done(a) is False
    assert stakes.tray_done("obl_nope") is False


def test_refresh_uses_the_reply_history_it_is_given(db):
    a = _row(what="share the deck", person="Sam Ortiz", ts=NOW, source_ref="whatsapp:ABC#share the deck")
    seen = []

    def hist(refs):
        seen.append(refs)
        return 6.0

    stakes.refresh(NOW, people=PEOPLE, ics_text="", classify=lambda n: "partner", reply_hours_for=hist)
    assert seen == [["whatsapp:ABC#share the deck"]]
    s = stakes.get(a)
    assert s["due_at"] == NOW + 24 * 3600 and "your usual reply time" in s["due_why"]   # 6 h, floored at half of 48


def test_a_cached_unknown_never_hides_a_personal_row(db):
    con = stakes.connect(db)
    with con:
        con.execute("INSERT INTO relationship_cache VALUES (?,?,?,?)", (ledger.person_key("Mom"), "other", "model", NOW))
    assert stakes.relationship_for("Mom", "personal", [], con=con)["relationship"] == "personal"
    assert stakes.relationship_for("Mom", "work", [], con=con)["relationship"] == "other"


def test_stale_rows_become_one_backlog_item_never_dropped(db):
    fresh = _row(what="send the pricing sheet")
    old1 = _row(what="old promise with money", person="Sam Ortiz", direction="promised")
    old2 = _row(what="old ask", person="Sam Ortiz")
    old3 = _row(what="older ask", person="Pat Lee")
    stakes.put(fresh, relationship="client", due_at=ts(2026, 12, 31, 18), due_source="named_date", now=NOW)
    stakes.put(old1, relationship="partner", due_at=NOW - 20 * 86400, due_source="shaw_promise",
               money_amount=900.0, now=NOW)
    stakes.put(old2, relationship="partner", due_at=NOW - 30 * 86400, due_source="relationship_default", now=NOW)
    stakes.put(old3, relationship="other", due_at=NOW - 40 * 86400, due_source="relationship_default", now=NOW)
    feed = stakes.contract_feed(NOW, people=[])
    assert [i["id"] for i in feed] == [fresh, "backlog"]
    bl = feed[-1]
    assert bl["title"] == "Old backlog (3)" and bl["count"] == 3 and bl["top_today"] is None
    groups = stakes.backlog_list(NOW, people=[])
    assert [g["person_name"] for g in groups] == ["Sam Ortiz", "Pat Lee"]
    assert [i["id"] for i in groups[0]["items"]] == [old1, old2]       # money/promised first
    assert stakes.tray_dismiss(old3, "snooze-ish") is False and ledger.get(old3)["status"] == "open"
    assert stakes.tray_dismiss(old3, "not_mine") is True
    assert ledger.get(old3)["status"] == "dropped" and stakes.get(old3)["cleared_as"] == "dismiss:not_mine"
    assert stakes.contract_feed(NOW, people=[])[-1]["count"] == 2


def test_a_fresh_signal_brings_a_backlog_row_back_with_a_new_due():
    old_date = {"by_when": "2026-11-20", "direction": "asked"}
    still = stakes.infer_due(old_date, relationship="partner", seen=ts(2026, 11, 10), now=NOW)
    assert still["due_source"] == "named_date"                          # nothing new: stays in backlog
    back = stakes.infer_due(old_date, relationship="partner", seen=NOW - 3600, now=NOW)
    assert back["due_source"] == "relationship_default" and back["due_at"] > NOW
    meet = stakes.infer_due(old_date, relationship="partner", seen=ts(2026, 11, 10), now=NOW,
                            meeting={"start": ts(2026, 12, 31, 15)})
    assert meet["due_source"] == "before_meeting"


def test_backlog_feed_is_exactly_what_contract_feed_folds(db):
    fresh = _row(what="send the pricing sheet")
    a = _row(what="old dated", person="Sam Ortiz")
    b = _row(what="old inferred", person="Pat Lee")
    h = _row(what="old handed", person="Lee Park")
    stakes.put(fresh, due_at=ts(2026, 12, 31, 18), due_source="named_date", now=NOW)
    stakes.put(a, due_at=NOW - 20 * 86400, due_source="named_date", now=NOW)
    stakes.put(b, due_at=NOW - 10 * 86400, due_source="relationship_default", money_note="money involved", now=NOW)
    stakes.put(h, due_at=NOW - 30 * 86400, due_source="named_date", now=NOW)
    ledger.mark_handed(h)
    items = stakes.backlog_feed(NOW, people=[])
    assert [(i["id"], i["stale_reason"]) for i in items] == [(b, "inferred_due_7d"), (a, "named_due_14d")]
    assert stakes.contract_feed(NOW, people=[])[-1]["count"] == len(items)
