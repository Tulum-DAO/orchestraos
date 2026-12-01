"""Plan step 2: quotes_sync end to end on a synthetic world: de-dup, speakers, links, idempotence, reconcile."""
import json
import sqlite3

import pytest

from services.arturo import quotes_store as qs
from services.arturo import quotes_sync as sync
from services.arturo.quotes_testdata import (cli_file, cli_row, day_row, make_recording, make_registry,
                                             make_threads_db, uid, world, write_jsonl)

A, B = uid(9002), uid(9001)          # B sorts first by path; A is the original session (earliest timestamp)


def build(paths):
    make_registry(paths["orch"],
                  {"bluebird": {"name": "Bluebird", "aliases": ["blue bird"], "agents": ["bluebird-dev"]},
                   "northwind": {"name": "Northwind", "aliases": ["northwind portal"], "agents": []}},
                  ["acme-co"],
                  {"pat": {"full_name": "Pat Example", "aliases": ["Patty"]}})
    cwd = "/work/seats/bluebird-dev"
    cli_file(paths["cli"], "-work-seats-bluebird-dev", A, [
        cli_row("start with the release notes", 10, session=A, ts="2026-10-01T09:00:00Z", cwd=cwd),
        cli_row("ship the hotfix today", 1, session=A, ts="2026-10-01T10:00:00Z", cwd=cwd),
        cli_row("[MSG from seat-a] relayed note", 2, session=A, cwd=cwd),
        cli_row("Context: This summary will be shown in a list", 3, session=A, cwd=cwd),
        cli_row("<pasted_content>log</pasted_content>\nwhy did the deploy fail here", 4, session=A, cwd=cwd,
                ts="2026-10-01T10:05:00Z"),
    ])
    # a forked session copies turn 1 under the same uuid into a new file with its own session id
    cli_file(paths["cli"], "-work-seats-bluebird-dev", B, [
        cli_row("ship the hotfix today", 1, session=B, ts="2026-10-01T10:00:00Z", cwd=cwd),
        cli_row("and tell the team", 5, session=B, ts="2026-10-01T11:00:00Z", cwd=cwd),
    ])
    cli_file(paths["cli"], "-tmp-claude-1001-x-scratchpad", uid(9003), [cli_row("a probe", 6, session=uid(9003))])
    write_jsonl(paths["day"] / "2026-10-01.jsonl", [
        day_row("ship the hotfix today", ts="2026-10-01T10:01:30Z", agent="bluebird-dev"),     # 90 s: same turn
        day_row("ship the hotfix today", ts="2026-10-01T10:03:20Z", agent="bluebird-dev"),     # 200 s: a new one
        day_row("tell the team, reworded", ts="2026-10-01T11:00:00Z", agent="bluebird-dev",
                citation={"transcript": "x", "uuid": uid(5), "part": 0}),                    # cites turn 5
        day_row("hook output", actor="hook"),
    ])
    write_jsonl(paths["day"] / "2026-08-01.jsonl", [
        day_row("old words from before the transcripts", ts="2026-08-01T10:00:00Z", agent="seat-old")])
    make_threads_db(paths["threads"], [("thread-1", "Northwind call")],
                    [("thread-1", 1, "user", "what is on today", 1790000000.0),
                     ("thread-1", 2, "assistant", "two meetings", 1790000001.0)])
    write_jsonl(paths["log_b"], [
        {"ts": "2026-09-21T14:13:21.500000+00:00", "channel": "jarvis-voice", "role": "Op One",
         "content": "what is on today", "content_type": "text"},
        {"ts": "2026-09-21T14:13:21.000000+00:00", "channel": "jarvis-voice", "role": "system",
         "content": "what is on today", "content_type": "text"}])                 # other speaker: kept
    write_jsonl(paths["log_a"], [
        {"timestamp": "2026-09-21T14:13:20.900000+00:00", "channel": "voice", "from": "operator", "to": "agent",
         "text": "what  is on today", "conversation_id": None, "message_id": None, "direction": "inbound"},
        {"timestamp": "2026-09-21T14:13:23.000000+00:00", "channel": "voice", "from": "operator", "to": "agent",
         "text": "what is on today", "conversation_id": None, "message_id": None, "direction": "inbound"},
        {"ts": "2026-09-21T14:30:00Z", "channel": "dashboard", "role": "operator", "content": "typed in the app"}])
    make_recording(paths["rec"], "2026-10-02-sync", "rec-1", [
        (0.0, 2.0, "Pat Example", "the acme-co renewal is next week"),
        (2.0, 3.0, "SPEAKER_1", "noted"),
        (3.0, 4.0, "Op One", "lets plan it"),
        (4.0, 5.0, "Robin Unknown", "I can help"),
        (5.0, 6.0, "Patty", ""),
    ], title="Bluebird weekly")
    make_recording(paths["rec"], "2026-10-03-generic", "rec-2", [(0, 1, "SPEAKER_0", "hello"),
                                                                 (1, 2, "Unknown Speaker 1", "hi there")],
                   title="Untitled")


@pytest.fixture()
def w(tmp_path, monkeypatch):
    paths = world(tmp_path, monkeypatch)
    build(paths)
    return paths


def q(paths, sql, *args):
    con = sqlite3.connect(paths["db"])
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def dump(paths):
    con = sqlite3.connect(paths["db"])
    try:
        return {t: con.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall()
                for t in ("conversations", "quotes", "speaker_map", "speaker_history")}
    finally:
        con.close()


def test_full_sync_stores_each_source(w):
    rep = sync.sync()
    assert {s: rep[s]["added"] for s in qs.SOURCES} == {"cli": 4, "cli-day": 2, "voice": 4, "recording": 6}
    assert q(w, "SELECT DISTINCT speaker FROM quotes WHERE source IN ('cli', 'cli-day')") == [("op-one",)]


def test_uuid_dedup_across_a_forked_copy_earliest_file_owns(w):
    rep = sync.sync(source="cli")
    assert rep["cli"]["merged"] == {"uuid": 1}
    rows = q(w, "SELECT quote_id, conv_id, locator FROM quotes WHERE turn_key = ?", uid(1))
    assert len(rows) == 1
    assert rows[0][0] == qs.quote_id("cli", A, uid(1)) and rows[0][1] == f"cli:{A}" and A in rows[0][2]
    assert q(w, "SELECT COUNT(*) FROM quotes WHERE turn_key = ?", uid(5)) == [(1,)]


def test_session_lost_rows_dedup_against_transcripts_within_two_minutes(w):
    rep = sync.sync()
    assert rep["cli-day"]["merged"] == {"cli-text": 1, "uuid": 1}
    day = q(w, "SELECT conv_id, ts, text FROM quotes WHERE source = 'cli-day' ORDER BY ts")
    assert day == [("cli-day:seat-old:2026-08-01", "2026-08-01T10:00:00.000Z", "old words from before the transcripts"),
                   ("cli-day:bluebird-dev:2026-10-01", "2026-10-01T10:03:20.000Z", "ship the hotfix today")]
    assert q(w, "SELECT source, session_lost FROM conversations WHERE conv_id = 'cli-day:seat-old:2026-08-01'") == \
        [("cli", 1)]


def test_voice_one_copy_per_text_speaker_and_two_seconds(w):
    rep = sync.sync(source="voice")
    assert rep["voice"]["merged"] == {"voice-copy": 2}
    rows = q(w, "SELECT speaker, ts, locator FROM quotes WHERE source = 'voice' AND text_norm_hash = ? ORDER BY ts",
             qs.norm_hash("what is on today"))
    assert [(r[0], r[1]) for r in rows] == [("op-one", "2026-09-21T14:13:20.000Z"),
                                            ("assistant", "2026-09-21T14:13:21.000Z"),
                                            ("op-one", "2026-09-21T14:13:23.000Z")]
    assert rows[0][2] == "threads.db:thread-1:1"                       # threads.db is read first and owns it


def test_recording_speakers_alias_mapped_generic_and_unmatched_null(w):
    sync.sync(source="recording")
    rows = dict(q(w, "SELECT speaker_raw, speaker FROM quotes WHERE conv_id = 'recording:rec-1'"))
    assert rows == {"Pat Example": "pat", "SPEAKER_1": None, "Op One": "op-one", "Robin Unknown": None}
    assert q(w, "SELECT label, speaker, how FROM speaker_map ORDER BY label") == [
        ("Op One", "op-one", "alias"), ("Pat Example", "pat", "alias")]
    assert q(w, "SELECT COUNT(*) FROM speaker_history") == [(2,)]
    assert q(w, "SELECT speaker_how FROM quotes WHERE speaker_raw = 'Pat Example'") == [("alias",)]


def test_a_generic_label_stays_null_through_a_full_sync(w):
    sync.sync()
    sync.sync()
    rows = q(w, "SELECT speaker, speaker_how FROM quotes WHERE speaker_raw IN ('SPEAKER_0', 'SPEAKER_1', "
             "'Unknown Speaker 1')")
    assert rows and all(r == (None, "unattributed") for r in rows)
    assert q(w, "SELECT COUNT(*) FROM speaker_map WHERE label LIKE 'SPEAKER%' OR label LIKE 'Unknown%'") == [(0,)]


def test_links_per_conversation_and_inherited_by_quotes(w):
    sync.sync()
    conv = {r[0]: r[1:] for r in q(w, "SELECT conv_id, project, company, link_how FROM conversations")}
    assert conv[f"cli:{A}"] == ("bluebird", None, "cwd")
    assert conv["voice:thread-1"] == ("northwind", None, "title-alias")
    assert conv["recording:rec-1"] == ("bluebird", "acme-co", "title-alias")
    assert conv["recording:rec-2"] == (None, None, "none")
    assert conv["cli-day:bluebird-dev:2026-10-01"] == ("bluebird", None, "seat")
    assert q(w, "SELECT DISTINCT project, company FROM quotes WHERE conv_id = 'recording:rec-1'") == \
        [("bluebird", "acme-co")]
    assert q(w, "SELECT started_at, ended_at FROM conversations WHERE conv_id = ?", f"cli:{A}") == \
        [("2026-10-01T09:00:00.000Z", "2026-10-01T10:05:00.000Z")]


@pytest.mark.parametrize("clear_checkpoints", [False, True])
def test_second_sync_adds_nothing_and_changes_nothing(w, clear_checkpoints):
    sync.sync()
    before = dump(w)
    if clear_checkpoints:                     # force a full re-read: INSERT OR IGNORE and de-dup must hold alone
        con = sqlite3.connect(w["db"])
        con.execute("DELETE FROM checkpoints")
        con.commit()
        con.close()
    rep = sync.sync()
    assert all(rep[s]["added"] == 0 for s in qs.SOURCES)
    assert sum(rep[s]["changed"] for s in qs.SOURCES) == 0
    assert dump(w) == before


def test_max_rows_stops_and_the_next_sync_resumes(w, tmp_path, monkeypatch):
    first = sync.sync(source="cli", max_rows=1)
    assert first["cli"]["added"] == 1
    sync.sync()
    resumed = dump(w)
    full = tmp_path / "full"
    full.mkdir()
    paths2 = world(full, monkeypatch)
    build(paths2)
    sync.sync()
    assert {t: len(v) for t, v in dump(paths2).items()} == {t: len(v) for t, v in resumed.items()}
    assert sorted(r[1] for r in dump(paths2)["quotes"]) == sorted(r[1] for r in resumed["quotes"])


def test_reconcile_adds_up_with_nothing_unexplained(w):
    sync.sync()
    rec = sync.reconcile()
    assert rec["ok"] is True
    for s in qs.SOURCES:
        r = rec[s]
        assert r["raw"] == sum(r["skipped"].values()) + sum(r["merged"].values()) + r["in_db"], s
        assert r["unexplained"] == 0 and r["missing"] == 0 and r["extra"] == 0, s
    assert rec["cli"]["skipped"]["compaction-summary"] == 1
    assert rec["cli"]["skipped"]["tmp-project"] == 1
    assert rec["cli"]["machine_marked_stored"] == 0
    assert rec["recording"]["recordings"] == {"seen": 2, "no_segments": 0, "all_generic": 1, "diarized_flag": 2}
    assert rec["recording"]["speakers"] == {"mapped": 2, "generic_null": 3, "named_unmatched_null": 1}


def test_reconcile_sees_what_a_partial_sync_left_out(w):
    sync.sync(source="cli", max_rows=1)
    rec = sync.reconcile()
    assert rec["ok"] is False
    assert rec["cli"]["missing"] == 3 and rec["cli"]["unexplained"] == 3
    assert rec["voice"]["missing"] == 4


def test_cli_entry_points(w, capsys):
    assert sync.main(["sync", "--source", "cli-day"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out) == {"cli-day"} and out["cli-day"]["added"] == 4      # no transcripts synced yet: no merges
    assert sync.main(["status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["quotes"]["cli-day"] == 4 and st["db_exists"] is True
    assert sync.main(["reconcile"]) == 1                                 # cli never synced: not reconciled
    assert json.loads(capsys.readouterr().out)["ok"] is False
