"""Transcripts scope. Scratch directories only. Fixtures use invented names and no real calls."""
import json
import os
import sqlite3
import time

import pytest

from accountability import ledger, peer_api, transcripts_api as api

SENTINEL = "SENTINEL-FRAGMENT-9f3a"
TOKEN = "SENTINEL-TOKEN-share"
LINK = "SENTINEL-SOURCE-LINK"
AUDIO = "SENTINEL-AUDIO-URL"
FOLDER_TOKEN = "folder-token-qx"
LIVE_POCKET = os.path.realpath(os.path.expanduser("~/pocket-recordings"))
LIVE_DB = os.path.realpath(os.path.expanduser("~/.orchestra/state/tasks.db"))


def _fence(path: str) -> None:
    real = os.path.realpath(path)
    assert real != LIVE_POCKET
    assert not real.startswith(LIVE_POCKET + os.sep)
    assert real != LIVE_DB
    assert "pocket-recordings" not in real or real.startswith("/tmp")


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "recs"
    root.mkdir()
    people = tmp_path / "people.db"
    deny = tmp_path / "deny.txt"
    deny.write_text("# none\n")
    audit = tmp_path / "audit.log"
    acc = tmp_path / "obligations.db"
    monkeypatch.setenv("POCKET_RECORDINGS_DIR", str(root))
    monkeypatch.setenv("PEOPLE_DB", str(people))
    monkeypatch.setenv("PEER_API_DENYLIST", str(deny))
    monkeypatch.setenv("REGISTER_PEER_AUDIT_LOG", str(audit))
    monkeypatch.setenv("ACCOUNTABILITY_DB", str(acc))
    for path in (str(root), str(people), str(deny), str(audit), str(acc)):
        _fence(path)
    peer_api._RECORDINGS.clear()
    ledger.connect(str(acc)).close()
    con = sqlite3.connect(people)
    con.execute("CREATE TABLE people (name TEXT, aliases TEXT, recording_ids TEXT, tenant_id TEXT,"
                " merged_into TEXT, email TEXT, phone TEXT)")
    con.commit()
    con.close()
    return {"root": root, "people": people, "deny": deny, "audit": audit, "acc": acc}


def _md(title, summary, turns, extra_heading="Notes"):
    lines = [f"# {title}", "", "## Summary", summary, "", f"## {extra_heading}", "A heading."]
    lines += ["", "## Transcript", ""]
    lines += turns
    return "\n".join(lines) + "\n"


def _add(world, folder, recording_id, category, title, summary, turns, **meta):
    folder_path = world["root"] / folder
    folder_path.mkdir()
    doc = {"recording_id": recording_id, "title": title, "created_at": meta.get("created_at", "2026-03-01T12:00:00Z"),
           "duration": meta.get("duration", 120), "category": category,
           "share_token": TOKEN, "source_link": LINK, "audioUrl": AUDIO}
    (folder_path / "meta.json").write_text(json.dumps(doc))
    (folder_path / "transcript.md").write_text(_md(title, summary, turns))
    peer_api._RECORDINGS.clear()
    return recording_id


def _person(world, name, folders, aliases=None, tenant="shaw", merged=None):
    con = sqlite3.connect(world["people"])
    con.execute("INSERT INTO people (name, aliases, recording_ids, tenant_id, merged_into, email, phone)"
                " VALUES (?,?,?,?,?,?,?)",
                (name, json.dumps(aliases or []), json.dumps(folders), tenant, merged,
                 "hidden@example.test", "5550100"))
    con.commit()
    con.close()


def _obligation(world, oid, card, source_ref, excerpt):
    con = ledger.connect(str(world["acc"]))
    con.execute("INSERT INTO obligations (id, person, person_key, what, direction, kind, status,"
                " card_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (oid, "Ada Example", "ada example", "send the note", "asked", "work", "open",
                 card, 1, 1))
    con.execute("INSERT INTO evidence (obligation_id, source, source_ref, label, ts, excerpt, added_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (oid, "postcall", source_ref, "Sample label", 1, excerpt, 1))
    con.commit()
    con.close()


def _blob(body) -> str:
    return json.dumps(body)


def test_live_paths_are_not_in_use(world):
    _fence(os.environ["POCKET_RECORDINGS_DIR"])
    _fence(os.environ["PEOPLE_DB"])


def test_fragment_is_absent_however_it_is_referenced(world):
    rid = "11111111-1111-1111-1111-111111111111"
    folder = f"2026-03-01-{FOLDER_TOKEN}"
    _add(world, folder, rid, "fragment", f"Title {SENTINEL}", f"Summary {SENTINEL}",
         ["**SPEAKER_00** _[00:01]_", f"words {SENTINEL}"])
    _person(world, "Ada Example", [folder])
    oid, card = "obl_aaaabbbbcccc", "apr_testcard0001"
    _obligation(world, oid, card, f"pocket:{rid}#src_1", f"excerpt {SENTINEL}")
    found = api.find("friday", person="Ada Example")
    assert found[0] == 200 and found[1] == {"results": [], "note": "no recordings"}
    assert SENTINEL not in _blob(found[1]) and FOLDER_TOKEN not in _blob(found[1])
    for ref in (rid, f"pocket:{rid}", oid, card):
        status, body = api.pull("friday", ref)
        assert status == 404 and body == {"error": "not found"}
        assert SENTINEL not in _blob(body)


def test_deny_listed_call_is_absent(world):
    rid = "22222222-2222-2222-2222-222222222222"
    _add(world, "2026-03-02-sample-call", rid, "call-client", "A sample call", "Nothing secret",
         ["**SPEAKER_00** _[00:10]_", "hello there"])
    world["deny"].write_text(rid.upper() + "\n")
    status, body = api.find("friday", topic="sample")
    assert status == 200 and body["results"] == []
    assert api.pull("friday", rid)[0] == 404


def test_recategorising_drops_the_call_on_the_next_read(world):
    rid = "33333333-3333-3333-3333-333333333333"
    folder = world["root"] / "2026-03-03-sample-call"
    _add(world, folder.name, rid, "call-client", "Kept call", "A summary line",
         ["**SPEAKER_00** _[00:05]_", "kept words"])
    assert api.pull("friday", rid)[0] == 200
    meta = json.loads((folder / "meta.json").read_text())
    meta["category"] = "fragment"
    meta_path = folder / "meta.json"
    meta_path.write_text(json.dumps(meta))
    # The category index re-reads a meta.json when its mtime changes. Bump it so a
    # same-second rewrite cannot keep the old category.
    os.utime(meta_path, (time.time() + 5, time.time() + 5))
    assert api.pull("friday", rid) == (404, {"error": "not found"})


def test_unknown_category_and_broken_meta_are_not_served(world):
    _add(world, "2026-03-04-sample-call", "44444444-4444-4444-4444-444444444444", "",
         "No category", "summary", ["**SPEAKER_00** _[00:01]_", "x"])
    broken = world["root"] / "2026-03-05-sample-call"
    broken.mkdir()
    (broken / "meta.json").write_text("{not json")
    (broken / "transcript.md").write_text("# x\n\n## Summary\nnope\n\n## Transcript\n**SPEAKER_00** _[00:01]_\nz\n")
    assert api.find("friday", topic="category")[1]["results"] == []
    assert api.find("friday", topic="nope")[1]["results"] == []


def test_narrow_and_unknown_are_forbidden_and_the_sentinel_stays_out(world):
    rid = "55555555-5555-5555-5555-555555555555"
    _add(world, "2026-03-06-sample-call", rid, "call-client", f"Title {SENTINEL}", f"Sum {SENTINEL}",
         ["**SPEAKER_00** _[00:01]_", SENTINEL])
    monkey_peers = frozenset({"friday", "narrowbot"})
    peer_api.PEERS = monkey_peers
    try:
        for who in ("narrowbot", "stranger"):
            for call in (api.find(who, topic="title"), api.pull(who, rid, mode="full")):
                assert call[0] == 403
                assert SENTINEL not in _blob(call[1])
    finally:
        peer_api.PEERS = frozenset({"friday"})


def test_narrow_callers_do_not_get_a_rate_limit(world, monkeypatch):
    monkeypatch.setattr(peer_api, "PEERS", frozenset({"friday", "narrowbot"}))
    monkeypatch.setattr(peer_api, "READS_PER_HOUR", 2)
    for _ in range(5):
        assert api.find("narrowbot", topic="x")[0] == 403
    _add(world, "2026-03-07-sample-call", "66666666-6666-6666-6666-666666666666", "call-client",
         "Hello", "summary", ["**SPEAKER_00** _[00:01]_", "words"])
    assert api.find("friday", topic="hello")[0] == 200


def test_find_requires_a_filter_and_caps_the_limit(world):
    assert api.find("friday")[0] == 400
    for i in range(51):
        _add(world, f"2026-04-{i+1:02d}-sample-call" if i < 30 else f"2026-05-{i-29:02d}-sample-call",
             f"77777777-7777-7777-7777-{i:012d}", "call-client", f"Batch {i}", "batch summary",
             ["**SPEAKER_00** _[00:01]_", "batch"])
    status, body = api.find("friday", topic="batch", limit=500)
    assert status == 200 and len(body["results"]) == 50
    assert body["note"] == "topic searches titles and summaries"


def test_full_pages_on_turn_boundaries_without_overlap(world):
    rid = "88888888-8888-8888-8888-888888888888"
    turns = []
    for i in range(7):
        turns += [f"**SPEAKER_00** _[00:{i:02d}]_", "x" * 10000]
    _add(world, "2026-06-01-sample-call", rid, "pitch-inbound", "Long call", "short summary", turns)
    status, first = api.pull("friday", rid, mode="full", from_turn=0)
    assert status == 200 and first["truncated"] is True and first["next_turn"] == 6
    assert [t["i"] for t in first["turns"]] == [0, 1, 2, 3, 4, 5]
    assert all("part" not in t for t in first["turns"])
    assert sum(len(t["text"]) for t in first["turns"]) <= 60000
    status, second = api.pull("friday", rid, mode="full", from_turn=first["next_turn"])
    assert [t["i"] for t in second["turns"]] == [6]
    assert "truncated" not in second


def test_span_window_and_hour_timestamps(world):
    rid = "99999999-9999-9999-9999-999999999999"
    turns = [
        "**Riley Quinn** _[01:00]_", "early",
        "**Riley Quinn** _[01:30]_", "edge",
        "**Riley Quinn** _[1:02:00]_", "hour form",
        "**Riley Quinn** _[02:00]_", "center",
        "**Riley Quinn** _[02:30]_", "other edge",
        "**Riley Quinn** _[03:00]_", "late",
    ]
    _add(world, "2026-06-02-sample-call", rid, "call-client", "Span call", "span summary", turns)
    status, body = api.pull("friday", rid, mode="span", at="02:00", around_s=30)
    assert status == 200
    # 02:00 +/- 30s is 01:30 through 02:30. 1:02:00 is 3720s, outside that window.
    assert [t["at"] for t in body["turns"]] == ["01:30", "02:00", "02:30"]
    assert [t["text"] for t in body["turns"]] == ["edge", "center", "other edge"]
    hour = api.pull("friday", rid, mode="span", at="1:02:00", around_s=0)
    assert [t["text"] for t in hour[1]["turns"]] == ["hour form"]


def test_untimestamped_turns_are_null_and_span_skips_them(world):
    rid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    turns = ["**SPEAKER_01**", "no clock", "**SPEAKER_01** _[02:00]_", "has a clock"]
    _add(world, "2026-06-03-sample-call", rid, "call-client", "Bare header", "summary", turns)
    full = api.pull("friday", rid, mode="full")
    assert full[1]["turns"][0]["at"] is None and full[1]["turns"][0]["text"] == "no clock"
    span = api.pull("friday", rid, mode="span", at="02:00", around_s=10)
    assert [t["text"] for t in span[1]["turns"]] == ["has a clock"]
    assert span[1]["note"] == "turns without a timestamp were skipped"
    bare = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    folder = world["root"] / "2026-06-04-sample-call"
    folder.mkdir()
    (folder / "meta.json").write_text(json.dumps({
        "recording_id": bare, "title": "No headers", "created_at": "2026-06-04T00:00:00Z",
        "duration": 10, "category": "call-client"}))
    (folder / "transcript.md").write_text("# No headers\n\n## Summary\n\n\n## Transcript\njust words and no header\n")
    peer_api._RECORDINGS.clear()
    pulled = api.pull("friday", bare, mode="full")
    assert pulled[1]["turns"] == [{"i": 0, "speaker": "", "at": None, "text": "just words and no header"}]


def test_missing_summary_falls_back_to_the_first_turns(world):
    rid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    folder = world["root"] / "2026-06-05-sample-call"
    folder.mkdir()
    (folder / "meta.json").write_text(json.dumps({
        "recording_id": rid, "title": "No summary", "created_at": "2026-06-05T00:00:00Z",
        "duration": 10, "category": "call-client"}))
    (folder / "transcript.md").write_text(
        "# No summary\n\n## Transcript\n**SPEAKER_00** _[00:01]_\n" + ("fallback words " * 80) + "\n")
    peer_api._RECORDINGS.clear()
    gist = api.pull("friday", rid, mode="gist")
    assert gist[0] == 200 and gist[1]["gist"].startswith("fallback words")
    assert len(gist[1]["gist"]) <= 600
    # The fallback is transcript text. Topic search must not use it, and the snippet stays empty.
    assert api.find("friday", topic="fallback")[1]["results"] == []
    listed = api.find("friday", date_from="2026-06-05", date_to="2026-06-05")
    assert listed[1]["results"][0]["snippet"] == ""
    assert listed[1]["results"][0]["recording_id"] == rid


def test_hidden_fields_never_leave_and_topic_ignores_the_transcript(world):
    rid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    _add(world, f"2026-06-06-{FOLDER_TOKEN}", rid, "call-client", "Visible title", "Visible summary",
         ["**SPEAKER_00** _[00:01]_", "transcript-only-word"])
    _person(world, "Ben Sample", [f"2026-06-06-{FOLDER_TOKEN}"], aliases=["Benny Sample"])
    found = api.find("friday", person="benny sample")
    blob = _blob(found[1])
    for secret in (TOKEN, LINK, AUDIO, FOLDER_TOKEN, "hidden@example.test", "5550100"):
        assert secret not in blob
    assert found[1]["results"][0]["people"] == ["Ben Sample"]
    assert api.find("friday", topic="transcript-only-word")[1]["results"] == []
    assert api.find("friday", topic="visible summary")[1]["results"]


def test_unknown_person_matches_a_person_whose_calls_are_all_excluded(world):
    rid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
    folder = "2026-06-07-sample-call"
    _add(world, folder, rid, "fragment", "Hidden", "hidden summary",
         ["**SPEAKER_00** _[00:01]_", "hidden"])
    _person(world, "Cara Example", [folder])
    hidden = api.find("friday", person="Cara Example")
    missing = api.find("friday", person="Nobody Example")
    assert hidden == missing == (200, {"results": [], "note": "no recordings"})


def test_a_recording_id_in_an_excluded_copy_is_withheld(world):
    rid = "ffffffff-ffff-ffff-ffff-ffffffffffff"
    _add(world, "2026-06-08-sample-call", rid, "call-client", "One copy", "summary",
         ["**SPEAKER_00** _[00:01]_", "one"])
    _add(world, "2026-06-09-sample-call", rid, "fragment", "Other copy", "summary",
         ["**SPEAKER_00** _[00:02]_", "two"])
    assert api.find("friday", topic="one copy")[1]["results"] == []
    assert api.pull("friday", rid)[0] == 404


def test_audit_records_the_id_and_never_the_text(world):
    rid = "12121212-1212-1212-1212-121212121212"
    _add(world, "2026-06-10-sample-call", rid, "call-client", f"Title {SENTINEL}", f"Sum {SENTINEL}",
         ["**SPEAKER_00** _[00:01]_", SENTINEL])
    assert api.pull("friday", rid, mode="full")[0] == 200
    assert api.find("friday", person="Nobody Example", topic=SENTINEL)[0] == 200
    found = api.find("friday", topic=SENTINEL)
    assert found[0] == 200 and [r["recording_id"] for r in found[1]["results"]] == [rid]
    log = world["audit"].read_text()
    assert rid in log
    assert SENTINEL not in log
    assert "Title" not in log
    assert '"text": true' in log
    assert '"filters": ["person", "topic"]' in log


def test_missing_and_excluded_404s_are_identical(world):
    rid = "13131313-1313-1313-1313-131313131313"
    _add(world, "2026-06-11-sample-call", rid, "ad", "An ad", "ad summary",
         ["**SPEAKER_00** _[00:01]_", "ad"])
    missing = api.pull("friday", "14141414-1414-1414-1414-141414141414")
    excluded = api.pull("friday", rid)
    assert missing == excluded == (404, {"error": "not found"})


def test_hour_header_and_merged_people_are_skipped(world):
    rid = "15151515-1515-1515-1515-151515151515"
    folder = "2026-06-12-sample-call"
    _add(world, folder, rid, "call-inbound", "Inbound", "inbound summary",
         ["**SPEAKER_02** _[1:00:05]_", "late"])
    _person(world, "Merged Person", [folder], merged="someone-else")
    _person(world, "Live Person", [folder], tenant="operator")
    body = api.pull("friday", f"pocket:{rid}#src_9", mode="gist")[1]
    assert body["people"] == ["Live Person"]
    assert body["gist"] == "inbound summary"
    assert "call-inbound".startswith("call-")
    span = api.pull("friday", rid, mode="span", at=3605, around_s=0)
    assert span[1]["turns"][0]["text"] == "late"


def test_pull_by_obligation_and_card_and_dates_and_a_long_turn(world):
    rid = "16161616-1616-1616-1616-161616161616"
    _add(world, "2026-01-02-sample-call", rid, "call-client", "Early call", "early summary",
         ["**Ada Example** _[00:01]_", "line one", "line two"], created_at="2026-01-02T01:00:00Z")
    late = "17171717-1717-1717-1717-171717171717"
    _add(world, "2026-01-09-sample-call", late, "call-client", "Late call", "late summary",
         ["**SPEAKER_00** _[00:01]_", "y" * 60001, "**SPEAKER_00** _[00:02]_", "after the long turn"],
         created_at="2026-01-09T01:00:00Z")
    oid, card = "obl_ccccddddeeee", "apr_testcard0002"
    _obligation(world, oid, card, f"pocket:{rid}#src_2", "EXCERPT-TOKEN-not-returned")
    for ref in (oid, card, f"pocket:{rid}#src_2"):
        status, body = api.pull("friday", ref, mode="gist")
        assert status == 200 and body["recording_id"] == rid
        assert "EXCERPT-TOKEN-not-returned" not in _blob(body)
    full = api.pull("friday", rid, mode="full")
    assert full[1]["turns"][0]["text"] == "line one\nline two"
    window = api.find("friday", date_from="2026-01-01", date_to="2026-01-05")
    assert [r["recording_id"] for r in window[1]["results"]] == [rid]
    both = api.find("friday", date_from="2026-01-01", date_to="2026-01-09")
    assert [r["recording_id"] for r in both[1]["results"]] == [late, rid]
    status, paged = api.pull("friday", late, mode="full")
    assert status == 200 and paged["truncated"] is True and paged["next_turn"] == 1
    assert len(paged["turns"]) == 1 and paged["turns"][0]["part"] == 1
    assert len(paged["turns"][0]["text"]) == 60000
    assert set(paged["turns"][0]) == {"i", "speaker", "at", "text", "part"}
    rest = api.pull("friday", late, mode="full", from_turn=paged["next_turn"])
    assert rest[1]["turns"][0]["part"] == 2 and rest[1]["turns"][0]["text"] == "y"
    assert rest[1]["turns"][1]["text"] == "after the long turn" and "part" not in rest[1]["turns"][1]
    assert paged["turns"][0]["text"] + rest[1]["turns"][0]["text"] == "y" * 60001
    assert sum(len(t["text"]) for t in paged["turns"]) <= 60000
    assert sum(len(t["text"]) for t in rest[1]["turns"]) <= 60000
def test_people_db_defaults_to_the_tasks_db(monkeypatch):
    monkeypatch.delenv("PEOPLE_DB", raising=False)
    assert api._people_db() == os.path.expanduser("~/.orchestra/state/tasks.db")


def test_span_budget_continues_inside_the_window(world):
    rid = "19191919-1919-1919-1919-191919191919"
    turns = []
    for i in range(7):
        turns += [f"**SPEAKER_00** _[02:0{i}]_", "s" * 10000]
    turns += ["**SPEAKER_00**", "untimed words", "**SPEAKER_00** _[20:00]_", "outside the window"]
    _add(world, "2026-08-01-sample-call", rid, "call-client", "Wide span", "span summary", turns)
    status, first = api.pull("friday", rid, mode="span", at="02:00", around_s=900)
    assert status == 200 and first["truncated"] is True and first["next_turn"] == 6
    assert [t["i"] for t in first["turns"]] == [0, 1, 2, 3, 4, 5]
    assert sum(len(t["text"]) for t in first["turns"]) <= 60000
    assert "untimed" not in _blob(first) and "outside" not in _blob(first)
    assert first["note"] == "turns without a timestamp were skipped"
    status, second = api.pull("friday", rid, mode="span", at="02:00", around_s=900, from_turn=first["next_turn"])
    assert status == 200
    assert [t["text"][:1] for t in second["turns"]] == ["s"]
    assert second["turns"][0]["i"] == 6
    assert "truncated" not in second
    assert "untimed" not in _blob(second) and "outside" not in _blob(second)


def test_a_long_turn_splits_on_a_line_boundary(world):
    rid = "20202020-2020-2020-2020-202020202020"
    line_a = "a" * 40000
    line_b = "b" * 40000
    _add(world, "2026-08-02-sample-call", rid, "call-client", "Lines", "line summary",
         ["**SPEAKER_00** _[00:01]_", line_a, line_b])
    status, first = api.pull("friday", rid, mode="full")
    assert status == 200 and first["truncated"] is True
    assert first["turns"][0]["text"] == line_a and first["turns"][0]["part"] == 1
    second = api.pull("friday", rid, mode="full", from_turn=first["next_turn"])
    assert second[1]["turns"][0]["part"] == 2
    assert first["turns"][0]["text"] + second[1]["turns"][0]["text"] == line_a + "\n" + line_b
    assert len(second[1]["turns"][0]["text"]) <= 60000


def test_pull_refuses_a_span_without_at_before_lookup(world):
    served = "21212121-2121-2121-2121-212121212121"
    _add(world, "2026-08-03-sample-call", served, "call-client", "Present", "summary",
         ["**SPEAKER_00** _[00:01]_", "here"])
    missing_span = api.pull("friday", "18181818-1818-1818-1818-181818181818", mode="span")
    present_span = api.pull("friday", served, mode="span", at=None)
    assert missing_span[0] == 400 and present_span[0] == 400
    assert missing_span[1] == present_span[1]
