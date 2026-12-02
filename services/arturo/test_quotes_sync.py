"""Plan step 2: quotes_sync end to end on a synthetic world: de-dup, speakers, links, idempotence, reconcile."""
import json
import sqlite3

import pytest

from services.arturo import quotes_store as qs
from services.arturo import quotes_sync as sync
from services.arturo.quotes_testdata import (cli_file, cli_row, day_row, make_recording, make_registry,
                                             make_threads_db, uid, world, write_jsonl)

A, B = uid(9002), uid(9001)          # B sorts first by path; A is the original session (earliest timestamp)
TEMPLATE = "Run the standard morning checklist for this seat and report each failing step back to the pm"
SECRET = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # pragma: allowlist secret (fake test fixture)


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
        cli_row("please summarise the open pull requests for me", 7, session=A, cwd=cwd, ts="2026-10-01T10:10:00Z",
                entrypoint="sdk-cli"),                                       # a headless prompt: skipped
        cli_row(TEMPLATE, 8, session=A, cwd=cwd, ts="2026-10-01T10:20:00Z"),
    ])
    # a forked session copies turn 1 under the same uuid into a new file with its own session id
    cli_file(paths["cli"], "-work-seats-bluebird-dev", B, [
        cli_row("ship the hotfix today", 1, session=B, ts="2026-10-01T10:00:00Z", cwd=cwd),
        cli_row("and tell the team", 5, session=B, ts="2026-10-01T11:00:00Z", cwd=cwd),
        cli_row(TEMPLATE, 9, session=B, ts="2026-10-01T11:10:00Z", cwd=cwd),
    ])
    cli_file(paths["cli"], "-tmp-claude-1001-x-scratchpad", uid(9003), [cli_row("a probe", 6, session=uid(9003))])
    # the transcript horizon is 09:00 on 10-01 (turn 10, the earliest transcript user turn)
    write_jsonl(paths["day"] / "2026-10-01.jsonl", [
        day_row("start with the release notes", ts="2026-10-01T08:59:30Z", agent="bluebird-dev"),  # 30 s: same turn
        day_row("ship the hotfix today", ts="2026-10-01T10:01:30Z", agent="bluebird-dev"),         # after the horizon
        day_row("tell the team, reworded", ts="2026-10-01T08:00:00Z", agent="bluebird-dev",
                citation={"transcript": "x", "uuid": uid(5), "part": 0}),                        # cites turn 5
        day_row("please summarise the open pull requests for me", ts="2026-10-01T07:00:00Z",
                agent="bluebird-dev"),                                       # the skipped headless prompt again
        day_row("hook output", actor="hook"),
        day_row("an operator note typed before transcripts existed", ts="2026-10-01T06:00:00Z", agent="bluebird-dev"),
    ])
    write_jsonl(paths["day"] / "2026-08-01.jsonl", [
        day_row("old words from before the transcripts", ts="2026-08-01T10:00:00Z", agent="seat-old"),
        day_row(TEMPLATE, ts="2026-08-01T11:00:00Z", agent="seat-old")])           # third conversation: a template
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
                                                                 (1, 2, "Unknown Speaker 1", f"hi, key {SECRET}")],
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
                for t in ("conversations", "quotes", "speaker_map", "speaker_history", "quote_scores", "text_convs",
                          "prefix_convs", "cli_seen")}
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


def test_session_lost_rows_only_before_the_horizon_and_not_seen_in_transcripts(w):
    rep = sync.sync()
    assert rep["cli-day"]["merged"] == {"cli-text": 1, "transcript-skipped-text": 1, "transcript-uuid": 1}
    assert rep["cli-day"]["skipped"] == {"actor-hook": 1, "after-horizon": 1, "template": 1}
    day = q(w, "SELECT conv_id, ts, text FROM quotes WHERE source = 'cli-day' ORDER BY ts")
    assert day == [("cli-day:seat-old:2026-08-01", "2026-08-01T10:00:00.000Z", "old words from before the transcripts"),
                   ("cli-day:bluebird-dev:2026-10-01", "2026-10-01T06:00:00.000Z",
                    "an operator note typed before transcripts existed")]
    assert q(w, "SELECT MIN(ts) FROM cli_seen") == [("2026-10-01T09:00:00.000Z",)]
    assert q(w, "SELECT source, session_lost FROM conversations WHERE conv_id = 'cli-day:seat-old:2026-08-01'") == \
        [("cli", 1)]


def test_template_text_in_three_conversations_is_never_stored(w):
    rep = sync.sync()
    assert rep["cli"]["skipped"]["template"] == 2
    assert q(w, "SELECT COUNT(*) FROM quotes WHERE text = ?", TEMPLATE) == [(0,)]


def test_a_text_that_becomes_a_template_later_is_scored_not_deleted(w, tmp_path):
    rm = w["day"] / "2026-08-01.jsonl"
    write_jsonl(rm, [day_row("old words from before the transcripts", ts="2026-08-01T10:00:00Z", agent="seat-old")])
    sync.sync()
    assert q(w, "SELECT COUNT(*) FROM quotes WHERE text = ?", TEMPLATE) == [(2,)]    # two conversations: kept
    cli_file(w["cli"], "-work-seats-bluebird-dev", uid(9004), [cli_row(TEMPLATE, 11, session=uid(9004),
                                                                       ts="2026-10-02T08:00:00Z")])
    rep = sync.sync()
    assert rep["cli"]["skipped"] == {"template": 1}
    rows = q(w, "SELECT s.rules FROM quotes q JOIN quote_scores s USING (quote_id) WHERE q.text = ?", TEMPLATE)
    assert [json.loads(r[0]) for r in rows] == [["became-template"], ["became-template"]]
    rec = sync.reconcile()
    assert rec["ok"] is True and rec["cli"]["stored_then_template"] == 2


def test_secrets_never_reach_the_store(w):
    sync.sync()
    assert q(w, "SELECT COUNT(*) FROM quotes WHERE text LIKE ?", f"%{SECRET}%") == [(0,)]
    (meta,) = q(w, "SELECT meta FROM quotes WHERE text LIKE '%[REDACTED:github]%'")[0]
    assert json.loads(meta)["redacted"] == 1


def test_every_by_elimination_quote_is_scored(w):
    sync.sync()
    assert q(w, "SELECT COUNT(*) FROM quotes WHERE speaker_how = 'by-elimination'") == [(6,)]
    assert q(w, "SELECT COUNT(*) FROM quote_scores") == [(6,)]


def test_cli_day_alone_needs_the_transcripts_first(w, capsys):
    assert sync.main(["sync", "--source", "cli-day"]) == 1
    assert "sync cli first" in json.loads(capsys.readouterr().out)["cli-day"]["error"]
    assert q(w, "SELECT COUNT(*) FROM quotes") == [(0,)]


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
    assert conv[f"cli:{A}"] == ("bluebird", None, "seat")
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
    assert rec["cli"]["skipped"] == {"compaction-summary": 1, "msg-from": 1, "sdk-entrypoint": 1, "template": 2,
                                     "tmp-project": 1}
    assert rec["cli"]["merged"] == {"uuid": 1}
    assert rec["cli-day"]["skipped"] == {"actor-hook": 1, "after-horizon": 1, "template": 1}
    assert rec["cli-day"]["merged"] == {"cli-text": 1, "transcript-skipped-text": 1, "transcript-uuid": 1}
    assert rec["cli"]["machine_marked_stored"] == 0
    assert rec["recording"]["redacted"] == {"turns": 1, "secrets": 1} and rec["cli"]["redacted"]["turns"] == 0
    assert sum(rec["machine_suspect"].values()) == 6 and rec["unscored"] == 0
    assert set(rec["machine_suspect"]) == {"0", "(0,0.3]", "(0.3,0.6]", "(0.6,1]"}
    assert rec["recording"]["recordings"] == {"seen": 2, "no_segments": 0, "all_generic": 1, "diarized_flag": 2}
    assert rec["recording"]["speakers"] == {"mapped": 2, "generic_null": 3, "named_unmatched_null": 1}


def test_reconcile_sees_what_a_partial_sync_left_out(w):
    sync.sync(source="cli", max_rows=1)
    rec = sync.reconcile()
    assert rec["ok"] is False
    assert rec["cli"]["missing"] == 3 and rec["cli"]["unexplained"] == 3
    assert rec["voice"]["missing"] == 4


def test_cli_entry_points(w, capsys):
    assert sync.main(["sync", "--source", "cli"]) == 0
    # alone, the transcripts hold the long text in two conversations only: kept, and scored once it is a template
    assert json.loads(capsys.readouterr().out)["cli"]["added"] == 6
    assert sync.main(["sync", "--source", "cli-day"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert isinstance(out.pop("wall_s"), float)
    assert set(out) == {"cli-day"} and out["cli-day"]["added"] == 2
    assert sync.main(["status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["quotes"]["cli-day"] == 2 and st["db_exists"] is True
    assert sync.main(["reconcile"]) == 1                                 # voice never synced: not reconciled
    assert json.loads(capsys.readouterr().out)["ok"] is False



# --- round 3: the keep decision is a pure function of the corpus --------------------------------------------

def _rows(paths):
    con = sqlite3.connect(paths["db"])
    try:
        return sorted(con.execute("SELECT quote_id, conv_id, seq, ts, text, speaker, speaker_how, project, company "
                                  "FROM quotes"))
    finally:
        con.close()


@pytest.mark.parametrize("order", ["by-path", "reversed", "shuffled"])
def test_shuffled_read_order_and_a_cleared_checkpoint_resync_give_identical_rows(w, tmp_path, monkeypatch, order):
    """Whatever order the filesystem lists files in, the same rows come out: the keep decision (fork owner,
    de-dup, templates, horizon) is a function of the corpus, not of reading order. "by-path" lists the forked
    copy before the original session, the order a missing timestamp sort would get wrong."""
    sync.sync()
    want = _rows(w)
    import pathlib
    import random
    real_glob, real_iterdir = pathlib.Path.glob, pathlib.Path.iterdir

    def reorder(fn):
        def inner(self, *a, **k):
            out = sorted(fn(self, *a, **k))
            if order == "reversed":
                out.reverse()
            elif order == "shuffled":
                random.Random(7).shuffle(out)
            return iter(out)
        return inner
    other = tmp_path / f"again-{order}"
    other.mkdir()
    paths2 = world(other, monkeypatch)
    build(paths2)
    monkeypatch.setattr(pathlib.Path, "glob", reorder(real_glob))
    monkeypatch.setattr(pathlib.Path, "iterdir", reorder(real_iterdir))
    sync.sync()
    assert [r[0] for r in _rows(paths2)] == [r[0] for r in want]
    con = sqlite3.connect(paths2["db"])
    con.execute("DELETE FROM checkpoints")
    con.commit()
    con.close()
    rep = sync.sync()
    assert all(rep[s]["added"] == 0 and rep[s]["changed"] == 0 for s in qs.SOURCES)
    assert sync.reconcile()["ok"] is True


def test_a_source_scrubbed_after_sync_keeps_its_ids(w):
    secret = "sk" + "_live_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"  # pragma: allowlist secret (fake test fixture)
    day = w["day"] / "2026-08-01.jsonl"
    write_jsonl(day, [day_row(f"pay with {secret} today", ts="2026-08-01T09:00:00Z", agent="seat-old")])
    sync.sync()
    before = dump(w)
    write_jsonl(day, [day_row("pay with <REDACTED> today", ts="2026-08-01T09:00:00Z", agent="seat-old")])
    con = sqlite3.connect(w["db"])
    con.execute("DELETE FROM checkpoints")
    con.commit()
    con.close()
    rep = sync.sync()
    assert rep["cli-day"]["added"] == 0 and dump(w)["quotes"] == before["quotes"]
    rec = sync.reconcile()
    assert rec["cli-day"]["missing"] == 0 and rec["cli-day"]["extra"] == 0 and rec["ok"] is True


def test_the_same_long_text_on_three_days_is_a_template(w):
    daily = "Nightly digest: list every open card older than a week and say who owns each one"
    cli_file(w["cli"], "-work-seats-bluebird-dev", uid(9005), [
        cli_row(daily, 20 + i, session=uid(9005), ts=f"2026-10-0{i + 2}T07:00:00Z") for i in range(3)])
    rep = sync.sync()
    assert rep["cli"]["skipped"]["template"] == 2 + 3          # the round-2 template plus the daily prompt
    assert q(w, "SELECT COUNT(*) FROM quotes WHERE text = ?", daily) == [(0,)]


# --- round 4: template-repeat and near-machine ----------------------------------------------------------------

def test_a_text_repeated_in_one_conversation_is_a_template_short_ones_stay(w):
    cron = "nightly: sweep the queue, close stale cards and post the digest to the channel"
    write_jsonl(w["day"] / "2026-08-02.jsonl",
                [day_row(cron, ts=f"2026-08-02T0{h}:00:00Z", agent="seat-cron") for h in range(4)]
                + [day_row("continue", ts=f"2026-08-02T1{m}:00:00Z", agent="seat-cron") for m in range(10)])
    rep = sync.sync()
    assert rep["cli-day"]["skipped"]["template-repeat"] == 4
    assert q(w, "SELECT COUNT(*) FROM quotes WHERE text = ?", cron) == [(0,)]
    assert q(w, "SELECT COUNT(*) FROM quotes WHERE text = 'continue'") == [(10,)]
    assert sync.reconcile()["cli-day"]["skipped"]["template-repeat"] == 4


NEAR_SESSION = uid(9006)


def _near_world(w):
    cli_file(w["cli"], "-work-seats-bluebird-dev", NEAR_SESSION, [
        cli_row("please rebuild the nightly index and report back to the fleet", 30, session=NEAR_SESSION,
                ts="2026-10-03T07:00:00Z", entrypoint="sdk-cli"),                               # machine wording
        cli_row("kindly regenerate the daily index and summary back to the fleet", 31, session=NEAR_SESSION,
                ts="2026-10-03T07:05:00Z"),                                                     # a paraphrase
        cli_row("please rebuild the nightly index and report back to the fleet, thanks everyone", 32,
                session=NEAR_SESSION, ts="2026-10-03T07:10:00Z"),                               # close, not the same
        cli_row("lunch with the design team on friday next week, all of us together", 33, session=NEAR_SESSION,
                ts="2026-10-03T07:15:00Z"),                                                     # unrelated
    ])


def test_near_machine_skips_a_paraphrase_keeps_the_rest_and_leaves_an_audit_trail(w, capsys):
    _near_world(w)
    rep = sync.sync()
    assert rep["cli"]["skipped"]["near-machine"] == 1
    texts = {r[0] for r in q(w, "SELECT text FROM quotes WHERE conv_id = ?", f"cli:{NEAR_SESSION}")}
    assert texts == {"please rebuild the nightly index and report back to the fleet, thanks everyone",
                     "lunch with the design team on friday next week, all of us together"}
    (cos,) = q(w, "SELECT n.max_cos FROM quote_near n JOIN quotes q USING (quote_id) WHERE q.text LIKE '%thanks%'")[0]
    assert 0.80 <= cos < 0.92
    (rules,) = q(w, "SELECT s.rules FROM quote_scores s JOIN quotes q USING (quote_id) WHERE q.text LIKE '%thanks%'")[0]
    assert "near-machine-soft" in json.loads(rules)
    con = sqlite3.connect(w["index"])
    rows = con.execute("SELECT candidate_locator, ref_locator, cos FROM skipped_near_machine").fetchall()
    con.close()
    assert len(rows) == 1 and uid(31) in rows[0][0] and uid(30) in rows[0][1] and rows[0][2] >= 0.92
    assert sync.main(["audit-knn", "--n", "5", "--seed", "1"]) == 0
    audit = json.loads(capsys.readouterr().out)
    assert audit == [{"candidate_locator": rows[0][0], "cos": rows[0][2], "ref_locator": rows[0][1]}]
    rec = sync.reconcile()
    assert rec["ok"] is True and rec["cli"]["skipped"]["near-machine"] == 1
    assert rec["cli"]["near_machine_soft_kept"] == 1
    assert rec["near_machine"]["kept_cos"][">=0.92"] == 0 and rec["near_machine"]["kept_cos"]["[0.8,0.92)"] == 1
    assert rec["near_machine"]["knn_skips_recorded"] == 1


def test_near_machine_is_idempotent_on_a_cleared_checkpoint_resync(w):
    _near_world(w)
    sync.sync()
    before = dump(w)
    con = sqlite3.connect(w["db"])
    con.execute("DELETE FROM checkpoints")
    con.commit()
    con.close()
    rep = sync.sync()
    assert all(rep[s]["added"] == 0 and rep[s]["changed"] == 0 for s in qs.SOURCES)
    assert dump(w) == before
