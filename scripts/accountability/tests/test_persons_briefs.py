"""persons (the person spine) + briefs (one view per person)."""
import json
import os
import sqlite3

import pytest

from accountability import briefs, ledger, persons

NOW = 1798790400  # 2027-01-01 05:00Z

PEOPLE = [
    {"id": "p_dana", "name": "Dana Reyes", "aliases": ["Dana", "Dana Reyz"], "relationship": "client"},
    {"id": "p_so", "name": "Sam Ortiz", "aliases": ["Sammy Ortiz"], "relationship": "prospect"},
    {"id": "p_sk", "name": "Sam Okafor", "aliases": [], "relationship": "contact"},
    {"id": "p_ap", "name": "Alexander Petrov", "aliases": ["Alex Petrov"], "relationship": "contact"},
    {"id": "p_amo", "name": "Alex Moreau", "aliases": [], "relationship": "contact"},
    {"id": "p_dan", "name": "Juno", "aliases": [], "phone": "+1 555 010 8205", "relationship": "client_team"},
]


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_TZ", "America/New_York")
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner")
    persons.reset_cache()
    yield p
    persons.reset_cache()


def _row(person, what, ref, direction="promised", **kw):
    return ledger.record(person=person, what=what, direction=direction, source=kw.pop("source", "postcall"),
                         source_ref=ref, ts=NOW - 3600, now=NOW - 3600, similar=False, **kw)["id"]


def _apply(db, speakers=None, levels=("high", "medium")):
    prop = persons.propose(db, people=PEOPLE, speakers=speakers or {})
    persons.apply(prop, levels, path=db, now=NOW)
    return prop


def _keys(db, like):
    con = sqlite3.connect(db)
    try:
        return {r[0] for r in con.execute("SELECT person_key FROM obligations WHERE person_key LIKE ?", (like,))}
    finally:
        con.close()


# --- the spine ---

def test_people_db_aliases_fold_every_spelling_into_one_key(db):
    for i, n in enumerate(["Dana Reyes", "Dana", "Dana Reyz"]):
        _row(n, f"send deck version {i}", f"pocket:r{i}#a")
    assert len(_keys(db, "%dana%")) == 3
    _apply(db)
    assert _keys(db, "%dana%") == {"dana reyes"}


def test_person_key_resolves_aliases_for_new_rows_and_matching(db):
    _row("Dana Reyes", "send the event page draft", "pocket:r1#a")
    _apply(db)
    assert ledger.raw_key("Dana") == "dana"
    assert ledger.person_key("Dana") == "dana reyes"
    got = ledger.record(person="Dana", what="send the event page draft", direction="promised",
                        source="intake:whatsapp", source_ref="wa:1", ts=NOW, now=NOW)
    assert got["attached"], "a later 'Dana' sighting attaches to the Dana Reyes row"


def test_never_merge_pair_from_the_register(db):
    _row("Sam Ortiz", "send the fleet proposal", "pocket:r1#a")
    _row("Sam Okafor", "book the villa tour", "pocket:r2#a")
    persons.never_merge("Sam Ortiz", "Sam Okafor", db)
    prop = persons.propose(db, people=PEOPLE, speakers={})
    prop["keys"]["high"].append({"alias_key": "sam okafor", "person_key": "sam ortiz",
                                 "display": "Sam Ortiz", "rule": "forced", "rows": 1, "open": 1})
    persons.apply(prop, ("high",), path=db, now=NOW)
    assert _keys(db, "sam%") == {"sam ortiz", "sam okafor"}


def test_bare_first_name_two_people_carry_is_never_merged_key_wide(db):
    _row("Alex Petrov", "fix the onboarding bug", "pocket:r1#a")
    _row("Alex", "send the pitch deck", "pocket:r9#a")
    prop = _apply(db)
    assert "alex" in {p["alias_key"] for p in prop["keys"]["ambiguous"]}
    assert "alex" in _keys(db, "alex%")


def test_bare_first_name_resolves_per_row_from_the_call_speakers(db):
    _row("Alex", "fix the draft-save error", "pocket:rec1#a")
    _apply(db, speakers={"rec1": ["Alexander Petrov"]})
    assert _keys(db, "alex%") == {"alexander petrov"}


def test_phone_key_maps_to_the_people_db_person(db):
    _row("+1 (555) 010-8205", "send the quote", "wa:1", source="intake:whatsapp")
    _apply(db)
    assert _keys(db, "%") == {"juno"}


def test_unattributed_row_takes_the_sole_counterpart_else_queues(db):
    a = _row(ledger.UNKNOWN_PERSON, "send the contract", "pocket:solo#a")
    b = _row(ledger.UNKNOWN_PERSON, "send the rates", "pocket:group#a")
    _apply(db, speakers={"solo": ["Dana Reyes"], "group": []})
    assert ledger.get(a)["person"] == "someone Dana mentioned"
    con = sqlite3.connect(db)
    assert [r[0] for r in con.execute("SELECT obligation_id FROM unattributed_queue")] == [b]


def test_high_only_leaves_medium_rows_alone(db):
    a = _row(ledger.UNKNOWN_PERSON, "send the contract", "pocket:solo#a")
    _apply(db, speakers={"solo": ["Dana Reyes"]}, levels=("high",))
    assert ledger.get(a)["person"] == ledger.UNKNOWN_PERSON


def test_undo_puts_a_row_back(db):
    oid = _row("Dana", "send deck", "pocket:r1#a")
    _apply(db)
    assert ledger.get(oid)["person"] == "Dana Reyes"
    assert persons.undo(oid, db)
    con = sqlite3.connect(db)
    assert con.execute("SELECT person, person_key FROM obligations WHERE id=?", (oid,)).fetchone() == ("Dana", "dana")


def test_apply_takes_a_backup_first(db, tmp_path):
    _row("Dana", "send deck", "pocket:r1#a")
    prop = persons.propose(db, people=PEOPLE, speakers={})
    out = persons.apply(prop, ("high",), path=db, now=NOW)
    assert out["backup"] and os.path.exists(out["backup"])
    assert oct(os.stat(out["backup"]).st_mode & 0o777) == "0o600"


# --- briefs ---

def _brief(db, key):
    briefs.refresh(NOW, db, people=PEOPLE, ics="")
    return briefs.get(key, db)


def test_rows_sharing_a_card_are_one_job_and_calls_are_only_you(db):
    a = _row("Dana Reyes", "pull the event audience", "pocket:r1#a")
    b = _row("Dana Reyes", "rank the audience by intent", "pocket:r1#b")
    c = _row("Dana Reyes", "call Dana back about the ticket", "pocket:r1#c")
    d = _row("Dana Reyes", "send the signed agreement", "pocket:r1#d", direction="owed")
    for oid in (a, b):
        ledger._set(oid, card_id="apr_one", owning_agent="pm-client", offer="build the audience", status="offered")
    briefs.classify_only_you(None, db, now=NOW)
    br = _brief(db, "Dana Reyes")
    assert [sorted(j["row_ids"]) for j in br["jobs"]] == [sorted([a, b])]
    assert br["jobs"][0]["state"] == "needs_you" and br["jobs"][0]["card_id"] == "apr_one"
    assert [o["row_id"] for o in br["only_you"]] == [c]
    assert [o["row_id"] for o in br["owed"]] == [d]
    assert br["counts"] == {"promised": 3, "asked": 0, "owed": 1, "done_7d": 0, "jobs": 1, "only_you": 1}
    assert len(br["headline"]) <= briefs.HEADLINE_CHARS


def test_headline_is_clipped_to_90_chars(db):
    _row("Dana Reyes", "build " + "a very long deliverable name " * 8, "pocket:r1#a")
    assert len(_brief(db, "dana reyes")["headline"]) <= 90


def test_no_brief_for_unattributed_and_dropped_when_nothing_open(db):
    _row(ledger.UNKNOWN_PERSON, "send the rates", "pocket:g#a")
    oid = _row("Dana Reyes", "send deck", "pocket:r1#a")
    briefs.refresh(NOW, db, people=PEOPLE, ics="")
    assert briefs.get(ledger.UNKNOWN_PERSON, db) is None
    ledger.mark_done(oid, db)
    out = briefs.refresh(NOW, db, people=PEOPLE, ics="")
    assert out["dropped"] == 1 and briefs.get("dana reyes", db) is None


def test_refresh_skips_unchanged_people(db):
    oid = _row("Dana Reyes", "send deck", "pocket:r1#a")
    assert briefs.refresh(NOW, db, people=PEOPLE, ics="")["written"] == 1
    assert briefs.refresh(NOW, db, people=PEOPLE, ics="") == {"written": 0, "unchanged": 1, "dropped": 0}
    ledger.mark_handed(oid, db)
    assert briefs.refresh(NOW, db, people=PEOPLE, ics="")["written"] == 1
    assert briefs.get("dana reyes", db)["jobs"][0]["state"] == "prep"


def test_seen_stamps_the_brief(db):
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    briefs.refresh(NOW, db, people=PEOPLE, ics="")
    assert briefs.seen("dana reyes", db, now=NOW + 60)["last_seen_by_shaw_at"] == NOW + 60


def test_only_you_rule():
    assert briefs.only_you_rule("Call Sanjay back tomorrow")
    assert briefs.only_you_rule("Pay Marlo the $40")
    assert not briefs.only_you_rule("Draft a reply to Juno")


def test_sole_counterpart_is_brief_placement_not_identity(db):
    a = _row(ledger.UNKNOWN_PERSON, "intro the insurance agent", "pocket:solo#a")
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    _apply(db, speakers={"solo": ["Dana Reyes"]})
    row = ledger.get(a)
    assert row["person"] == "someone Dana mentioned"
    con = sqlite3.connect(db)
    assert con.execute("SELECT person_key FROM obligations WHERE id=?", (a,)).fetchone()[0] == "dana reyes"
    br = _brief(db, "dana reyes")
    assert br["display_name"] == "Dana Reyes"
    job = next(j for j in br["jobs"] if a in j["row_ids"])
    assert job["third_party"] == "someone Dana mentioned"
    assert persons.undo(a, db) and ledger.get(a)["person"] == ledger.UNKNOWN_PERSON


def test_job_id_groups_a_prep_job_without_a_card(db):
    a = _row("Dana Reyes", "pull the list", "pocket:r1#a")
    b = _row("Dana Reyes", "write the note", "pocket:r1#b")
    briefs.connect(db).close()
    for oid in (a, b):
        ledger._set(oid, owning_agent="pm-client", status="handed")
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE obligations SET job_id='job_abc', job_deliverable='lead pack for Dana' WHERE id IN (?,?)", (a, b))
    br = _brief(db, "Dana Reyes")
    assert [(j["job_id"], j["deliverable"], j["state"]) for j in br["jobs"]] == [("job_abc", "lead pack for Dana", "prep")]


def test_when_is_absolute_and_inferred_dues_have_no_clock_time():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    due = int(datetime(2027, 1, 2, 20, 58, tzinfo=ZoneInfo("America/New_York")).timestamp())
    assert briefs._when(due, NOW, "relationship_default") == "due Sat Jan 2"
    assert briefs._when(due, NOW, "before_meeting") == "due Sat Jan 2 8:58 pm"
    assert briefs._when(NOW - 86400, NOW, "named_date").startswith("was due Dec 31")


def test_lists_are_capped_and_counts_carry_totals(db):
    for i in range(8):
        _row("Dana Reyes", f"build deliverable number {i} for the launch", f"pocket:r{i}#a")
    br = _brief(db, "dana reyes")
    assert len(br["jobs"]) == briefs.LIST_CAP and br["counts"]["jobs"] == 8


def test_role_note_shows_in_why(db):
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    con = briefs.connect(db)
    with con:
        con.execute("INSERT INTO person_note (person_key, role, source, at) VALUES ('dana reyes','CEO, Acme','gm',1)")
    con.close()
    assert _brief(db, "dana reyes")["why"].split(" · ")[0].endswith("(CEO, Acme)")


def test_card_ids_are_uncapped_and_cover_result_cards_on_live_rows_only(db):
    # the tray folds every pending card of a person into their row: jobs[] is capped, card_ids is not
    ids = [_row("Dana Reyes", f"build deliverable number {i} for the launch", f"pocket:r{i}#a") for i in range(8)]
    for i, oid in enumerate(ids):
        ledger._set(oid, card_id=f"apr_offer{i}", owning_agent="pm-client", offer="do it", status="offered")
    ledger.mark_delivered(ids[0], "apr_person_card", db)
    ledger.mark_delivered(ids[1], "apr_person_card", db)   # one person card carries two rows
    ledger._set(ids[7], result_card_id="apr_stale_result")
    ledger.mark_done(ids[7], db)                           # no longer live: its cards are stale, not folded
    br = _brief(db, "dana reyes")
    assert len(br["jobs"]) == briefs.LIST_CAP
    assert br["card_ids"] == sorted({f"apr_offer{i}" for i in range(7)} | {"apr_person_card"})


def test_a_new_result_card_rewrites_the_brief(db):
    oid = _row("Dana Reyes", "send deck", "pocket:r1#a")
    briefs.refresh(NOW, db, people=PEOPLE, ics="")
    con = sqlite3.connect(db)
    with con:   # result card attached without touching updated_at (e.g. a by-hand fix)
        con.execute("UPDATE obligations SET result_card_id='apr_res' WHERE id=?", (oid,))
    assert briefs.refresh(NOW, db, people=PEOPLE, ics="")["written"] == 1
    assert briefs.get("dana reyes", db)["card_ids"] == ["apr_res"]


def test_seen_only_stamps_and_never_refreshes(db, monkeypatch):
    # POST /brief/<key>/seen must not scan the register or call the people API on every tap
    _row("Dana Reyes", "send deck", "pocket:r1#a")
    briefs.refresh(NOW, db, people=PEOPLE, ics="")

    def boom(*a, **k):
        raise AssertionError("seen() must not refresh")
    monkeypatch.setattr(briefs, "refresh", boom)
    assert briefs.seen("Dana Reyes", db, now=NOW + 60)["last_seen_by_shaw_at"] == NOW + 60
    assert briefs.seen("nobody at all", db, now=NOW + 60) is None
