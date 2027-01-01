"""calls_read + the first-name check, on SYNTHETIC calls and a synthetic message store (never real ones).

Two stores of calls: the owner's calls WITH ARTURO (voice-call records) and the calls the owner RECORDED with other
people. The caller never has to name the store: "my call with Jordan" is a recorded call, "our call" is a call with
Arturo, and anything unclear searches both and says which store each hit is from.

The replays at the bottom are a voice call's tool path: the caller asks about "the conversation I had with Jordan
earlier". Two different Jordans exist (one texts on WhatsApp, one was on a recorded call that afternoon and texts from a
bare number); Arturo must ask which one, naming each one's channel and source, instead of answering from the first
match; and "the call I had at 3 PM today" must reach that call's summary."""
import json
import os
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from services.arturo import calls_read as cr
from services.arturo import messages_read as mr

TZ = "America/Bogota"                                       # UTC-5, no DST
NOW = int(datetime(2026, 12, 2, 4, 30, tzinfo=timezone.utc).timestamp())       # 23:30 local, 12-01
CALL_AT = int(datetime(2026, 12, 1, 20, 52, 37, tzinfo=timezone.utc).timestamp())  # 15:52 local
SUMMARY = ("Jordan and a participant held a first intro call about running ads for a supplement brand. "
           "Jordan wants intent audiences; follow-up Thursday 3:30 PM.")


@pytest.fixture(autouse=True)
def _no_real_people_table(monkeypatch):
    """Never the real people table: a test that wants one passes people= (or patches load_people)."""
    monkeypatch.setenv(cr.PEOPLE_ENV, "http://127.0.0.1:9/no-people-table-in-tests")


def _recording(root, slug, title, created_at, duration, summary, body="Speaker 1: hello\nSpeaker 2: hi"):
    d = root / slug
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({
        "title": title, "created_at": datetime.fromtimestamp(created_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration": duration}))
    (d / "transcript.md").write_text(
        f"# {title}\n\n*Recorded:* x\n\n## Summary\n\n{summary}\n\n## Next Steps\n\n- follow up\n\n## Transcript\n\n{body}\n")
    return d


def _recordings(tmp_path):
    root = tmp_path / "recordings"
    _recording(root, "2026-12-01-supplement-ads-discussion", "Supplement Ads Discussion", CALL_AT, 2685.0, SUMMARY,
               body="Jordan: the private words of the call\n" * 500)
    _recording(root, "2026-12-01-homepage-review", "Homepage Review", CALL_AT - 5 * 3600, 1200.0,
               "Reviewed the homepage copy with the design partner.")
    _recording(root, "2026-11-20-old-call", "Old Call", CALL_AT - 11 * 86400, 600.0, "Jordan Old talked about pricing.")
    for i in range(4):                                       # a busy afternoon: more calls near 3 PM
        _recording(root, f"2026-12-01-extra-{i}", f"Extra Call {i}", CALL_AT + (i + 1) * 600, 300.0, "Routine check-in.")
    _recording(root, "2026-12-01-prospect-intro", "Prospect Intro Call", CALL_AT - 3 * 3600, 900.0,
               "A prospect intro call about pricing tiers.")
    (root / "no-meta-here").mkdir()
    bad = root / "2026-12-01-bad-meta"
    bad.mkdir()
    (bad / "meta.json").write_text('{"title": "Broken", "created_at": "yesterday-ish"}')
    return root


def _voice_calls(tmp_path):
    root = tmp_path / "voice-calls"
    root.mkdir()
    started = CALL_AT + 3 * 3600                             # 18:52 local: a call with Arturo
    (root / "vc_client_aaa111.json").write_text(json.dumps({
        "call_id": "vc_client_aaa111", "started_at": started, "ended_at": started + 300,
        "summary": "Voice call: 6 turns, 1 tool run.", "turns": [
            {"role": "user", "text": "Hey, you"}, {"role": "arturo", "text": "I'm here."},
            {"role": "user", "text": "Can you look at the launch checklist for the trial page"},
            {"role": "arturo", "text": "Sure, the checklist has three open items."},
            {"role": "tool", "tool": "read_file", "result": "private tool output"},
            {"role": "user", "text": "Okay remind me tomorrow about the trial page"}]}))
    (root / "not-json.json").write_text("{nope")
    return root


def _store(tmp_path, contacts=False):
    p = tmp_path / "intake-store.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE items (id TEXT PRIMARY KEY, source TEXT NOT NULL, thread TEXT, sender TEXT, from_me INTEGER,"
              " ts INTEGER, text TEXT, url TEXT, meta TEXT, source_id TEXT, summary TEXT, due TEXT, ingested_at INTEGER)")
    c.executemany("INSERT INTO items (id, source, thread, sender, from_me, ts, text, summary) VALUES (?,?,?,?,?,?,?,?)", [
        ("whatsapp:1", "whatsapp", "Pool Crew", "Jordan Pool", 0, NOW - 3000, "the pump is fixed", "says the pump is fixed"),
        ("whatsapp:2", "whatsapp", "Pool Crew", "Jordan Pool", 0, NOW - 2000, "restart the group", "restart the group"),
        # the other Jordan texts from a bare number: no name in the store at all
        ("imessage:3", "imessage", "+15550001111", "+15550001111", 0, NOW - 9000, "great call today", "great call today"),
        ("imessage:4", "imessage", "Casey Two", "Casey Two", 0, NOW - 500, "see you", "see you"),
        ("imessage:5", "imessage", "Dr Riley Okafor", "Dr Riley Okafor", 0, NOW - 400, "labs are in", "labs are in"),
        ("whatsapp:6", "whatsapp", "Riley Brook", "Riley Brook", 0, NOW - 300, "boat at 9", "boat at 9"),
    ])
    if contacts:   # the intake service's name for a number-only sender (last 10 digits -> name + aliases)
        c.execute("CREATE TABLE contacts (handle_key TEXT PRIMARY KEY, handle TEXT, name TEXT NOT NULL, aliases TEXT,"
                  " source TEXT, updated_at INTEGER)")
        c.execute("INSERT INTO contacts VALUES (?,?,?,?,?,?)",
                  ("5550001111", "+15550001111", "Jordan Reed", json.dumps(["Jordan Read", "Supplement JR"]), "test", NOW))
        # a NAMED sender that merely ends in the same digits is not that contact (codex)
        c.execute("INSERT INTO items (id, source, thread, sender, from_me, ts, text, summary) VALUES (?,?,?,?,?,?,?,?)",
                  ("whatsapp:7", "whatsapp", "Alex 5550001111", "Alex 5550001111", 0, NOW - 100, "hi", "hi"))
    c.commit()
    c.close()
    return p


def _roots(tmp_path):
    return {"rec_root": str(_recordings(tmp_path)), "vc_root": str(_voice_calls(tmp_path)), "tz": ZoneInfo(TZ),
            "now": NOW}


# ---- which store: from the owner's own words, never from the word "pocket" ---------------------------------------

@pytest.mark.parametrize("said, kind", [
    ("what happened on my call with Jordan", cr.OTHERS),                   # a named third party
    ("what did Jordan say on the call earlier", cr.OTHERS),
    ("the call I had at 3 today", cr.OTHERS),
    ("tell me about the prospect call", cr.OTHERS),
    ("the meeting I had with the design partner", cr.OTHERS),
    ("what did we talk about on our call", cr.WITH_YOU),
    ("when we talked earlier you mentioned the checklist", cr.WITH_YOU),
    ("you said something about the trial page", cr.WITH_YOU),
    ("the call I had with you this morning", cr.WITH_YOU),
    ("what was that call about", cr.BOTH),                                  # unclear: both, labelled
    ("", cr.BOTH),
])
def test_the_store_follows_the_owners_words(said, kind):
    assert cr.call_kind(said) == kind


# ---- finding a call ----------------------------------------------------------------------------------------------

def test_a_call_is_found_by_the_time_the_caller_gives_in_their_zone(tmp_path):
    found = cr.find(kind=cr.OTHERS, date="today", around="3 PM", **_roots(tmp_path))
    assert [r["id"] for r in found][:1] == ["2026-12-01-supplement-ads-discussion"], found
    assert found[0]["summary"].startswith("Jordan and a participant held a first intro call")
    assert len(found) <= cr.AROUND_MAX, found                # a voice answer names a few, not every call that day
    starts = [r["created_at"] for r in found]
    target = datetime(2026, 12, 1, 15, 0, tzinfo=ZoneInfo(TZ)).timestamp()
    assert all(abs(s - target) <= cr.AROUND_S for s in starts) and cr.AROUND_S == 90 * 60


def test_a_call_is_found_by_who_was_on_it(tmp_path):
    roots = _roots(tmp_path)
    found = cr.find(kind=cr.OTHERS, who="jordan", **roots)
    assert [r["id"] for r in found] == ["2026-12-01-supplement-ads-discussion", "2026-11-20-old-call"], found
    assert cr.find(kind=cr.OTHERS, who="nobody", **roots) == []


def test_our_call_is_found_among_the_calls_with_arturo(tmp_path):
    found = cr.find(kind=cr.WITH_YOU, about="trial page", **_roots(tmp_path))
    assert [r["id"] for r in found] == ["vc_client_aaa111"], found
    assert found[0]["store"] == cr.WITH_YOU


def test_an_unclear_ask_searches_both_and_says_which_store_each_hit_is_from(tmp_path):
    roots = _roots(tmp_path)
    said = cr.say_found(cr.find(kind=cr.BOTH, date="today", **roots), tz=roots["tz"])
    assert "[recorded call]" in said and "[your call with me]" in said, said


def test_the_spoken_result_is_the_summary_never_the_transcript(tmp_path):
    roots = _roots(tmp_path)
    said = cr.say_found(cr.find(kind=cr.OTHERS, who="jordan", **roots), tz=roots["tz"])
    assert "Supplement Ads Discussion" in said and "Tue 3:52 PM" in said and "45 min" in said
    assert "follow-up Thursday 3:30 PM" in said
    assert "private words of the call" not in said
    said = cr.say_found(cr.find(kind=cr.WITH_YOU, about="trial page", **roots), tz=roots["tz"])
    assert "launch checklist" in said and "private tool output" not in said
    assert "Hey, you" not in said                     # a greeting says nothing about what the call was about


def test_the_full_transcript_comes_only_on_ask_and_capped(tmp_path):
    roots = _roots(tmp_path)
    text = cr.transcript("2026-12-01-supplement-ads-discussion", rec_root=roots["rec_root"], vc_root=roots["vc_root"])
    assert "private words of the call" in text and len(text) <= cr.TRANSCRIPT_MAX_CHARS + 40
    text = cr.transcript("vc_client_aaa111", rec_root=roots["rec_root"], vc_root=roots["vc_root"])
    assert "Owner: Can you look at the launch checklist" in text and "Arturo: Sure" in text
    for bad in ("../intake-store.db", "no-such-call", "", "vc_../../x"):
        assert cr.transcript(bad, rec_root=roots["rec_root"], vc_root=roots["vc_root"]) is None, bad


def test_nothing_outside_the_recordings_folder_is_read_even_through_a_symlink(tmp_path):
    roots = _roots(tmp_path)
    outside = tmp_path / "outside"
    _recording(outside, "secret-call", "Secret Jordan Call", CALL_AT, 60.0, "Jordan outside the root")
    os.symlink(outside / "secret-call", os.path.join(roots["rec_root"], "2026-12-01-linked"))
    inner = os.path.join(roots["rec_root"], "2026-12-01-linked-file")
    os.mkdir(inner)
    os.symlink(outside / "secret-call" / "meta.json", os.path.join(inner, "meta.json"))
    os.symlink(outside / "secret-call" / "transcript.md", os.path.join(inner, "transcript.md"))
    found = cr.find(kind=cr.OTHERS, who="jordan", **roots)
    assert all("Secret" not in r["title"] for r in found), found
    assert cr.transcript("2026-12-01-linked", rec_root=roots["rec_root"], vc_root=roots["vc_root"]) is None
    assert cr.transcript("2026-12-01-linked-file", rec_root=roots["rec_root"], vc_root=roots["vc_root"]) is None


def test_missing_folders_find_nothing(tmp_path):
    assert cr.find(kind=cr.BOTH, who="jordan", rec_root=str(tmp_path / "gone"), vc_root=str(tmp_path / "gone2"),
                   tz=ZoneInfo(TZ), now=NOW) == []


# ---- the owner's zone --------------------------------------------------------------------------------------------

def test_the_owners_zone_comes_from_the_location_file(tmp_path, monkeypatch):
    monkeypatch.delenv(mr.TZ_ENV, raising=False)
    loc = tmp_path / "loc.json"
    loc.write_text(json.dumps({"tz": "Asia/Tokyo"}))
    monkeypatch.setenv(mr.LOCATION_ENV, str(loc))
    assert str(mr.owner_tz(str(tmp_path / "no-store.db"))) == "Asia/Tokyo"
    monkeypatch.setenv(mr.TZ_ENV, "Europe/Paris")                          # an explicit zone still wins
    assert str(mr.owner_tz(str(tmp_path / "no-store.db"))) == "Europe/Paris"


def test_a_bad_zone_falls_through_to_the_next_source(tmp_path, monkeypatch):
    # codex r2: an unknown zone in the location file must not skip the digest's zone
    monkeypatch.setenv(mr.TZ_ENV, "Mars/Olympus")
    loc = tmp_path / "loc.json"
    loc.write_text(json.dumps({"tz": "America/Invalid"}))
    monkeypatch.setenv(mr.LOCATION_ENV, str(loc))
    p = tmp_path / "s.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE daily_digest (date TEXT PRIMARY KEY, payload TEXT)")
    c.execute("INSERT INTO daily_digest VALUES ('2026-12-01', ?)", (json.dumps({"tz": "Asia/Tokyo"}),))
    c.commit()
    c.close()
    assert str(mr.owner_tz(str(p))) == "Asia/Tokyo"


# ---- the first-name check ----------------------------------------------------------------------------------------

def test_one_first_name_two_people_is_ambiguous_naming_channel_and_source(tmp_path):
    roots = _roots(tmp_path)
    people = cr.people_named("Jordan", store=str(_store(tmp_path)), rec_root=roots["rec_root"], tz=roots["tz"],
                             now=NOW)
    assert people == ["Jordan Pool (WhatsApp messages)",
                      "the Jordan from the recorded call 'Supplement Ads Discussion' (Tue 3:52 PM; no surname on record)"]


def test_every_sender_the_search_would_return_is_a_candidate(tmp_path):
    # the search matches a name anywhere in the sender ("Dr Riley Okafor"), so the check must too (codex)
    roots = _roots(tmp_path)
    people = cr.people_named("Riley", store=str(_store(tmp_path)), rec_root=roots["rec_root"], tz=roots["tz"], now=NOW)
    assert sorted(people) == ["Dr Riley Okafor (iMessage messages)", "Riley Brook (WhatsApp messages)"], people


def test_one_first_name_one_person_is_not_ambiguous(tmp_path):
    roots = _roots(tmp_path)
    people = cr.people_named("Casey", store=str(_store(tmp_path)), rec_root=roots["rec_root"], tz=roots["tz"], now=NOW)
    assert people == ["Casey Two (iMessage messages)"], people


# ---- names the intake service gave to number-only senders ---------------------------------------------------------

def test_a_number_only_sender_is_found_and_spoken_by_its_contact_name(tmp_path):
    store = str(_store(tmp_path, contacts=True))
    for asked in ("Jordan Reed", "jordan read", "Supplement JR"):           # the name or any alias
        rows = mr.search(sender=asked, path=store)
        assert [r["id"] for r in rows] == ["imessage:3"], (asked, rows)
        assert rows[0]["sender"] == "Jordan Reed", rows                       # a name, never the number, is spoken
    assert "Jordan Reed" in mr.say_rows(rows, "none", path=store) and "5550001111" not in mr.say_rows(rows, "none", path=store)
    assert [r["id"] for r in mr.search(sender="Jordan Pool", path=store)] == ["whatsapp:2", "whatsapp:1"]


def test_a_named_contact_is_a_candidate_for_its_first_name(tmp_path):
    roots = _roots(tmp_path)
    people = cr.people_named("Jordan", store=str(_store(tmp_path, contacts=True)), rec_root=roots["rec_root"],
                             tz=roots["tz"], now=NOW)
    assert people[:2] == ["Jordan Pool (WhatsApp messages)", "Jordan Reed (iMessage messages)"], people
    assert len(people) == 3 and "recorded call 'Supplement Ads Discussion'" in people[2], people


def test_a_store_without_contacts_still_works(tmp_path):
    assert mr.search(sender="Jordan Reed", path=str(_store(tmp_path))) == []


# ---- the people table: one row per person, with their channels and recorded calls ------------------------------

def _person(name, channels, recordings=(), aliases=None, last="2026-12-01T00:00Z"):
    """A people-table row as the API serves it: contact data in columns, aliases a list."""
    return {"name": name, "aliases": list(aliases or []), "channels": list(channels),
            "recording_ids": list(recordings), "last_contact": last,
            "context": "notes by hand\n\n[people_sync]\nmet: 2026-12-01 a call\n[/people_sync]"}


def _person_old_block(name, channels, recordings=(), aliases=None, last="2026-12-01T00:00Z"):
    """The earlier shape: aliases a JSON string, contact data inside the context block."""
    sync = (f"[people_sync]\nchannels: {', '.join(channels)}\nlast_contact: {last}\n"
            f"recordings: {json.dumps(list(recordings))}\n[/people_sync]")
    return {"name": name, "aliases": json.dumps(aliases) if aliases else None, "context": "notes by hand\n" + sync}


PEOPLE = [
    _person("Jordan Pool", ["whatsapp"], last="2026-12-02T03:40Z"),
    _person("Jordan Reed", ["imessage", "recording"], ["2026-12-01-supplement-ads-discussion", "2026-11-20-old-call"],
            aliases=["Jordan Read"], last="2026-12-02T01:00Z"),
    _person("Jordan Vale", ["recording"], ["2026-12-01-homepage-review"], last="2026-11-30T00:00Z"),
    _person("Casey Two", ["imessage"]),
]


def test_the_people_table_makes_one_candidate_per_person_with_their_calls(tmp_path):
    roots = _roots(tmp_path)
    people = cr.people_named("Jordan", store=str(_store(tmp_path, contacts=True)), rec_root=roots["rec_root"],
                             tz=roots["tz"], now=NOW, people=PEOPLE)
    assert people == [
        "Jordan Pool (WhatsApp messages)",
        "Jordan Reed (iMessage messages; recorded calls, latest 'Supplement Ads Discussion' Tue 3:52 PM)",
        "Jordan Vale (recorded call 'Homepage Review' Tue 10:52 AM)",
    ], people


def test_the_earlier_people_shape_still_reads(tmp_path):
    roots = _roots(tmp_path)
    old = [_person_old_block("Jordan Reed", ["imessage", "recording"], ["2026-12-01-supplement-ads-discussion"],
                             aliases=["Jordan Read"])]
    people = cr.people_named("Read", store=str(_store(tmp_path, contacts=True)), rec_root=roots["rec_root"],
                             tz=roots["tz"], now=NOW, people=old)
    assert people == ["Jordan Reed (iMessage messages; recorded call 'Supplement Ads Discussion' Tue 3:52 PM)"], people


def test_a_person_known_only_by_an_alias_is_still_one_candidate(tmp_path):
    roots = _roots(tmp_path)
    people = cr.people_named("Read", store=str(_store(tmp_path, contacts=True)), rec_root=roots["rec_root"],
                             tz=roots["tz"], now=NOW, people=PEOPLE)
    assert people == ["Jordan Reed (iMessage messages; recorded calls, latest 'Supplement Ads Discussion' Tue 3:52 PM)"]


def test_without_the_people_table_the_check_still_works(tmp_path, monkeypatch):
    monkeypatch.setenv(cr.PEOPLE_ENV, "http://127.0.0.1:9/nothing-listens-here")
    assert cr.load_people() == []
    roots = _roots(tmp_path)
    assert len(cr.people_named("Jordan", store=str(_store(tmp_path)), rec_root=roots["rec_root"], tz=roots["tz"],
                               now=NOW, people=[])) == 2


# ---- the replays through Arturo's tools --------------------------------------------------------------------------
from services.arturo.test_text_turn_brain import P  # noqa: E402,F401 — the shared proxy fixture


def _env(monkeypatch, tmp_path):
    monkeypatch.setenv(mr.STORE_ENV, str(_store(tmp_path)))
    monkeypatch.setenv(cr.REC_ENV, str(_recordings(tmp_path)))
    monkeypatch.setenv(cr.VC_ENV, str(_voice_calls(tmp_path)))
    monkeypatch.setenv(mr.TZ_ENV, TZ)
    monkeypatch.setattr(cr.time, "time", lambda: NOW)
    monkeypatch.setattr(cr, "load_people", lambda *a, **k: [])        # replays below: no people table


def test_replay_a_first_name_with_two_people_gets_a_which_one_question(P, tmp_path, monkeypatch):
    # "That was from a conversation I had with Jordan earlier. Can you tell me more about it?"
    _env(monkeypatch, tmp_path)
    out = P._as_turn({"principal": "fleet"}, P.execute_tool, "messages_search", {"sender": "Jordan"})
    assert out.startswith("AMBIGUOUS"), out
    assert "Jordan Pool (WhatsApp messages)" in out and "recorded call 'Supplement Ads Discussion'" in out
    assert "no surname on record" in out and "which one" in out.lower()
    assert "pump" not in out                       # no answer from the first match


def test_replay_with_the_people_table_asks_between_people_not_entries(P, tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    monkeypatch.setattr(cr, "load_people", lambda *a, **k: PEOPLE)
    out = P._as_turn({"principal": "fleet"}, P.execute_tool, "messages_search", {"sender": "Jordan"})
    assert out.startswith("AMBIGUOUS: 'Jordan' could be 3 people: Jordan Pool (WhatsApp messages); Jordan Reed"), out


def test_replay_a_full_name_still_searches(P, tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    out = P._as_turn({"principal": "fleet"}, P.execute_tool, "messages_search", {"sender": "Jordan Pool"})
    assert "pump is fixed" in out and not out.startswith("AMBIGUOUS"), out


def test_replay_the_call_i_had_at_3_pm_today_reaches_its_summary(P, tmp_path, monkeypatch):
    # "I'm referring to the call I had earlier, about 3 PM today." (no word "pocket")
    _env(monkeypatch, tmp_path)
    out = P._as_turn({"principal": "fleet"}, P.execute_tool, "calls_find",
                     {"said": "the call I had earlier, about 3 PM today", "date": "today", "around": "3 PM"})
    assert out.splitlines()[0].startswith("- [recorded call] Tue 3:52 PM"), out
    assert "follow-up Thursday 3:30 PM" in out and "[your call with me]" not in out
    full = P._as_turn({"principal": "fleet"}, P.execute_tool, "calls_read",
                      {"id": "2026-12-01-supplement-ads-discussion"})
    assert "private words of the call" in full


def test_replay_our_call_reaches_the_call_with_arturo(P, tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    out = P._as_turn({"principal": "fleet"}, P.execute_tool, "calls_find",
                     {"said": "what did we talk about on our call", "about": "trial page"})
    assert "[your call with me]" in out and "launch checklist" in out and "[recorded call]" not in out, out


def test_the_call_tools_answer_the_fleet_and_the_owners_devices_only(P, tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    for who in ("device:x", ""):
        out = P._as_turn({"principal": who}, P.execute_tool, "calls_find", {"who": "jordan"})
        assert "Supplement" not in out, (who, out)
    assert "calls_find" not in P._NON_FLEET_ALLOWED and "calls_read" not in P._NON_FLEET_ALLOWED
