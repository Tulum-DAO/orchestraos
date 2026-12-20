"""Plan step 2: the source readers. What is a quote, what is skipped and why, what is cut from the text, and
who said it. Synthetic data only: every file is written into tmp_path by quotes_testdata."""
import json

import pytest

from services.arturo import quotes_link as ql
from services.arturo import quotes_sources as src
from services.arturo import quotes_store as qs
from services.arturo.quotes_testdata import (cli_file, cli_row, day_row, make_recording, make_registry,
                                             make_threads_db, uid, write_jsonl)

SESSION = uid(9000)


@pytest.fixture()
def reg(tmp_path, monkeypatch):
    monkeypatch.setenv("QUOTES_OPERATOR", "op-one")
    monkeypatch.setenv("QUOTES_OPERATOR_ALIASES", "Op One")
    make_registry(tmp_path / "orch", {}, [], {"pat": {"full_name": "Pat Example", "aliases": ["Patty"]},
                                              "lee": {"full_name": "Lee Sample", "aliases": []}})
    return ql.Registry.load(tmp_path / "orch")


def read_cli(root, reg):
    r = src.CliReader(root, reg)
    turns = [t for t in r if isinstance(t, src.Turn)]
    return r, turns


# --- the CLI skip table, row by row ------------------------------------------------------------------------

# One example per CLI_SKIP row: (content, extra row fields, project dir). Each must be skipped for that reason.
EXAMPLES = {
    "tmp-project": ("ordinary words from a probe", {}, "-tmp-claude-1001-x-scratchpad"),
    "sidechain": ("words in a side chain", {"isSidechain": True}, None),
    "meta": ("meta row words", {"isMeta": True}, None),
    "sdk-entrypoint": ("driven by the sdk", {"entrypoint": "sdk-cli"}, None),
    "tool-result": ([{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}], {}, None),
    "system-reminder-only": ("<system-reminder>\nctx only\n</system-reminder>\n  ", {}, None),
    "agent-pointer": ("  /tmp/agent-init-seat-a.md  ", {}, None),
    "msg-from": ("[MSG from seat-a] please look at the queue", {}, None),
    "stop-hook": ("Stop hook feedback: tests failed", {}, None),
    "task-notification": ("<task-notification>done</task-notification>", {}, None),
    "approval-resolved": ("[APPROVAL RESOLVED card-1] yes", {}, None),
    "queue-digest": ("[QUEUE-DIGEST] three items", {}, None),
    "directive": ("[DIRECTIVE from pm] do it", {}, None),
    "long-msg": ("[LONG-MSG part 1] text", {}, None),
    "wal-delta": ("[WAL DELTA] lines", {}, None),
    "promote": ("[PROMOTE] seat", {}, None),
    "usage-limit": ("Your claude.ai usage limit was reached", {}, None),
    "command-name": ("<command-name>/clear</command-name>", {}, None),
    "local-command": ("<local-command-stdout>x</local-command-stdout>", {}, None),
    "command-message": ("<command-message>review</command-message>", {}, None),
    "compaction-summary": ("Context: This summary will be shown in a list of sessions", {}, None),
    "rotation-retired": ("[ROTATION] You were RETIRED at noon", {}, None),
    "request-interrupted": ("[Request interrupted by user for tool use]", {}, None),
    "hydrate-digest": ("ingest your hydrate digest at /tmp/x", {}, None),
    "fwd-from": ("[fwd from seat-b] the note", {}, None),
    "cron": ("[cron] nightly check", {}, None),
    "voice-call-ended": ("FYI from the bridge: Voice call ended, summary below", {}, None),
    "check-inbox": ("Check your inbox now and answer the pm", {}, None),
    "bash-output": ("<bash-stdout>ok</bash-stdout>", {}, None),
    "login-switched": ("The shared Claude login was switched to the spare", {}, None),
    "seat-init": ("You are seat-a. Read /tmp/agent-init-seat-a.md and start", {}, None),
    "seat-tag-mail": ("[seat-a-g12] status is green", {}, None),
    "gm-broadcast": ("gm: usage limit named for the fleet", {}, None),
    "seat-resumed": ("You are seat-a, resumed (session 3) after a restart", {}, None),
    "seat-successor": ("You are the successor for canonical seat seat-a", {}, None),
    "seat-promoted": ("You are the newly promoted CANONICAL seat", {}, None),
    # round 2: relayed words, fleet ids, more prefixes, headless job prompts
    "from-tag": ("[from seat-a] the operator says go", {}, None),
    "relayed": ("ok, relaying the operator's explicit go on the deploy", {}, None),
    "msg-id": ("please answer " + "msg" + "_" + "0" * 8 + " today", {}, None),
    "decision-id": ("see DEC-000001 for the call", {}, None),
    "direct-inject": ("this is a Direct Inject from the dashboard", {}, None),
    "relay-stage": ("RELAY STAGE 2: forward to the pm", {}, None),
    "manual-rotation": ("MANUAL ROTATION of seat-a now", {}, None),
    "rotation-grade": ("ROTATION GRADE: B, details follow", {}, None),
    "wake-from": ("WAKE from gm: check the queue", {}, None),
    "include-long-msg": ("Include [LONG-MSG part 2] next", {}, None),
    "probe": ("probe 3 (latency) ping", {}, None),
    "goal-extraction": ("You are a goal-extraction agent. Read the day", {}, None),
    "memory-extraction": ("You are a memory extraction agent for the fleet", {}, None),
    "distill-recording": ("Distill this recorded conversation into facts", {}, None),
    "classify-recording": ("Classify each Pocket recording below by topic", {}, None),
    "dream-agent": ("# You are the Dream Agent\nRun the nightly pass", {}, None),
    "security-review": ("Review this change for security issues please", {}, None),
    "role-play": ("You are role-playing a real person in a call", {}, None),
    "agent-prompt": ("Context first.\nYou are a careful code reviewer. Check the diff.", {}, None),
    # round 3
    "spawn-prompt": ("You are reports-page-3, successor to the last seat", {}, None),
    "askuser-probe": ("Use the AskUserQuestion tool to ask me one thing", {}, None),
    "warm-up": ("warm up: say hi", {}, None),
    "reply-ok": ("Quick check. Please reply with just the word \"ok\" and stop", {}, None),
    "bracket-tag": ("[gm ROTATION DRIVING] take over the queue", {}, None),
    "json-job": ("Here are ten notes from today. Read them and emit a JSON list of tasks", {}, None),
    "for-each": ("For each of the following items, give a one-line status", {}, None),
    "continued-session": ("This session is being continued from a previous conversation that ran out", {}, None),
    "new-task": ("--- NEW TASK ---\nfix the tests", {}, None),
    "via-seat": ("ship it today (via pm-bluebird) thanks", {}, None),
    "read-tmp": ("Read /tmp/brief-7.md and do what it says", {}, None),
    "operator-third-person": ("per Op One, ship the release tonight", {}, None),
    # round 4
    "gm-seat-tag": ("[gm] you are seated as canonical now", {}, None),
    "seat-tag-shout": ("[ops-bot] DEPLOY FAILED on main", {}, None),
    "caps-header": ("# LIVE CONTEXT (as of noon)\nthree items", {}, None),
    "role-header": ("## You are on call tonight", {}, None),
    "you-were": ("You were rotated at noon, pick up the queue", {}, None),
    "askuser-invoke": ("First thing, please invoke the AskUserQuestion tool for me", {}, None),
    "embedded-inject": ("asdfgh [from some-seat] Applied the patch", {}, None),
}


def test_every_skip_row_has_an_example_and_every_example_a_row():
    assert sorted(r[0] for r in src.CLI_SKIP) == sorted(EXAMPLES)
    assert len({r[0] for r in src.CLI_SKIP}) == len(src.CLI_SKIP)


@pytest.mark.parametrize("reason", sorted(EXAMPLES))
def test_cli_skip_row(tmp_path, reg, reason):
    content, extra, pdir = EXAMPLES[reason]
    cli_file(tmp_path / "cli", pdir or "-work-seats-seat-a", SESSION, [cli_row(content, 1, **extra)])
    r, turns = read_cli(tmp_path / "cli", reg)
    assert turns == [] and r.raw == 1 and dict(r.skips) == {reason: 1}


def test_compaction_prompts_are_their_own_reason(tmp_path, reg):
    rows = [cli_row("Context: This summary will be shown in a list. Summarise.", i) for i in range(3)]
    rows.append(cli_row("[MSG from seat-a] hi", 9))
    cli_file(tmp_path / "cli", "-work-x", SESSION, rows)
    r, _ = read_cli(tmp_path / "cli", reg)
    assert r.skips["compaction-summary"] == 3 and r.skips["msg-from"] == 1


def test_a_plain_turn_is_the_operators_by_elimination(tmp_path, reg):
    cli_file(tmp_path / "cli", "-work-seats-seat-a", SESSION,
             [{"type": "assistant", "message": {"role": "assistant", "content": "model text"}},
              cli_row("please ship the fix today", 1, cwd="/work/seats/seat-a")])
    r, turns = read_cli(tmp_path / "cli", reg)
    assert r.raw == 1 and not r.skips
    (t,) = turns
    assert (t.text, t.speaker, t.speaker_how, t.speaker_raw) == ("please ship the fix today", "op-one",
                                                                 "by-elimination", "user")
    assert (t.source, t.source_ref, t.turn_key) == ("cli", SESSION, uid(1))
    assert t.quote_id == qs.quote_id("cli", SESSION, uid(1)) and t.conv_id == f"cli:{SESSION}"
    assert t.cwd == "/work/seats/seat-a" and t.ts == "2026-10-01T10:00:00.000Z" and uid(1) in t.locator


def test_ambiguous_shapes_are_kept_for_the_hand_audit(tmp_path, reg):
    cli_file(tmp_path / "cli", "-work-x", SESSION, [cli_row("analyze its most recent response", 1),
                                                    cli_row("drain your queue", 2)])
    r, turns = read_cli(tmp_path / "cli", reg)
    assert len(turns) == 2 and not r.skips


def test_text_change_moves_no_cli_id(tmp_path, reg):
    cli_file(tmp_path / "a", "-work-x", SESSION, [cli_row("ship it", 1)])
    cli_file(tmp_path / "b", "-work-x", SESSION, [cli_row("ship it!", 1)])
    assert read_cli(tmp_path / "a", reg)[1][0].quote_id == read_cli(tmp_path / "b", reg)[1][0].quote_id


# --- strip rules: reminders, attachments, telegram, pasted blocks -------------------------------------------

@pytest.mark.parametrize("raw,want,pasted,channel", [
    ("<system-reminder>ctx</system-reminder>\nreal words here", "real words here", 0, None),
    ("[IMAGE: /tmp/shot.png] what is wrong in this screen", "what is wrong in this screen", 0, None),
    ("compare [FILE: /tmp/a.pdf] with the last one", "compare  with the last one", 0, None),
    ("[telegram] ship the release tonight", "ship the release tonight", 0, "telegram"),
    ("<pasted_content id=\"1\" lines=\"40\">a long log\nmore log</pasted_content>\nwhy does this fail?",
     "why does this fail?", 1, None),
    ("> line one of a mail\n> line two\n> line three\nmy answer: yes, go ahead", "my answer: yes, go ahead", 1, None),
    ("> only two quoted\n> lines here\nkeep all of this", "> only two quoted\n> lines here\nkeep all of this", 0,
     None),
    ("see below\n[MSG from seat-a] the forwarded note\nsecond line of it\n\nwhat do you make of it",
     "see below\n\nwhat do you make of it", 1, None),
])
def test_clean_keeps_only_the_words_typed(raw, want, pasted, channel):
    reason, text, p, ch = src.clean_cli_text(raw)
    assert (reason, text, p, ch) == (None, want, pasted, channel)


@pytest.mark.parametrize("raw,reason", [
    ("[IMAGE: /tmp/shot.png]", "attachment-only"),
    ("[FILE: /tmp/a.pdf] [IMAGE: /tmp/b.png]  ", "attachment-only"),
    ("<pasted_content>a big paste</pasted_content>\nthoughts?", "pasted-only"),
    ("> a\n> b\n> c\n", "pasted-only"),
    ("   ", "empty"),
    ("[telegram] [MSG from seat-a] hi", "msg-from"),
])
def test_clean_skip_outcomes(raw, reason):
    assert src.clean_cli_text(raw)[0] == reason


def test_image_only_content_list_is_attachment_only(tmp_path, reg):
    img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
    cli_file(tmp_path / "cli", "-work-x", SESSION, [cli_row([img], 1),
                                                    cli_row([{"type": "text", "text": "look at this"}, img], 2)])
    r, turns = read_cli(tmp_path / "cli", reg)
    assert dict(r.skips) == {"attachment-only": 1} and [t.text for t in turns] == ["look at this"]


def test_telegram_turn_keeps_channel_and_pasted_flag(tmp_path, reg):
    cli_file(tmp_path / "cli", "-work-x", SESSION,
             [cli_row("[telegram] call the client back", 1),
              cli_row("<pasted_content>x</pasted_content> please read the paste above", 2)])
    r, turns = read_cli(tmp_path / "cli", reg)
    assert turns[0].meta.get("channel") == "telegram" and turns[0].pasted == 0
    assert turns[1].pasted == 1 and turns[1].text == "please read the paste above"


def test_unparseable_user_line_is_counted_not_lost(tmp_path, reg):
    cli_file(tmp_path / "cli", "-work-x", SESSION, ['{"type": "user", "message": broken', cli_row("fine", 1)])
    r, turns = read_cli(tmp_path / "cli", reg)
    assert r.raw == 2 and dict(r.skips) == {"unparseable": 1} and len(turns) == 1


def test_cli_files_are_read_earliest_first(tmp_path, reg):
    cli_file(tmp_path / "cli", "-work-b", uid(9002), [cli_row("later file", 2, session=uid(9002),
                                                              ts="2026-10-02T00:00:00Z")])
    cli_file(tmp_path / "cli", "-work-a", uid(9001), [cli_row("earlier file", 1, session=uid(9001),
                                                              ts="2026-10-01T00:00:00Z")])
    _, turns = read_cli(tmp_path / "cli", reg)
    assert [t.text for t in turns] == ["earlier file", "later file"]


# --- session-lost CLI day files -----------------------------------------------------------------------------

def test_day_reader_keeps_cli_rows_skips_machine_actors_and_markers(tmp_path, reg):
    write_jsonl(tmp_path / "day" / "2026-08-01.jsonl", [
        day_row("move the launch to friday", ts="2026-08-01T10:00:00.000Z"),
        day_row("an app message", surface="ui"),
        day_row("hook text", actor="hook"),
        day_row("[MSG from seat-b] relayed", ts="2026-08-01T10:01:00Z"),
        day_row("Context: This summary will be shown in a list"),
        day_row("check the invoices", agent="seat-b", ts="2026-08-01T11:00:00Z",
                citation={"transcript": "x.jsonl", "uuid": uid(5), "part": 0}),
    ])
    r = src.CliDayReader(tmp_path / "day", reg)
    turns = [t for t in r if isinstance(t, src.Turn)]
    assert r.raw == 5                                            # the ui row is another surface, not a CLI turn
    assert dict(r.skips) == {"actor-hook": 1, "msg-from": 1, "compaction-summary": 1}
    a, b = turns
    assert (a.source, a.source_ref, a.conv_id, a.session_lost) == ("cli-day", "seat-a:2026-08-01",
                                                                   "cli-day:seat-a:2026-08-01", True)
    assert a.turn_key == qs.key_cli_day("seat-a", "2026-08-01", "2026-08-01T10:00:00Z", a.text)[2]
    assert a.speaker == "op-one" and a.speaker_how == "by-elimination" and a.speaker_raw == "operator"
    assert b.uuid == uid(5) and b.conv_id == "cli-day:seat-b:2026-08-01"


def test_day_text_change_moves_the_id(tmp_path, reg):
    write_jsonl(tmp_path / "a" / "2026-08-01.jsonl", [day_row("move the launch")])
    write_jsonl(tmp_path / "b" / "2026-08-01.jsonl", [day_row("move the launch!")])
    ia = [t for t in src.CliDayReader(tmp_path / "a", reg) if isinstance(t, src.Turn)][0].quote_id
    ib = [t for t in src.CliDayReader(tmp_path / "b", reg) if isinstance(t, src.Turn)][0].quote_id
    assert ia != ib


# --- voice --------------------------------------------------------------------------------------------------

def _voice_world(tmp_path):
    od = tmp_path / "orch"
    make_threads_db(od / "state" / "arturo" / "threads.db", [("thread-1", "Bluebird call")],
                    [("thread-1", 1, "user", "what is on today", 1790000000.0),
                     ("thread-1", 2, "assistant", "two meetings and a deploy", 1790000001.0)])
    write_jsonl(od / "state" / "arturo" / "unified-conversation.jsonl", [
        {"ts": "2026-09-21T14:13:21.500000+00:00", "channel": "jarvis-voice", "role": "Op One",
         "content": "what is on today", "content_type": "text"},
        {"ts": "2026-09-21T14:13:30.000000+00:00", "channel": "jarvis-voice", "role": "system",
         "content": "anything else?", "content_type": "text"},
    ])
    write_jsonl(od / "state" / "unified-conversation.jsonl", [
        {"timestamp": "2026-09-21T14:13:20.900000+00:00", "channel": "voice", "from": "operator", "to": "agent",
         "text": "what  is on today", "conversation_id": None, "message_id": None, "direction": "inbound"},
        {"timestamp": "2026-09-21T14:20:00.000000+00:00", "channel": "voice", "from": "operator", "to": "agent",
         "text": "what is on today", "conversation_id": "c-9", "message_id": "m-9", "direction": "inbound"},
        {"ts": "2026-09-21T14:30:00Z", "channel": "dashboard", "role": "operator", "content": "typed in the app"},
        {"ts": "2026-09-21T14:31:00Z", "channel": "voice", "role": "kai", "content": "a guest speaks"},
    ])
    return od


def test_voice_reader_reads_all_three_stores_both_sides(tmp_path, reg):
    od = _voice_world(tmp_path)
    r = src.VoiceReader(od, reg)
    turns = [t for t in r if isinstance(t, src.Turn)]
    assert r.raw == 8 and dict(r.skips) == {"channel-not-voice": 1}
    by = {(t.speaker_raw, t.text): t for t in turns}
    t1 = by[("user", "what is on today")]
    assert (t1.conv_id, t1.turn_key, t1.speaker, t1.speaker_how, t1.title) == \
        ("voice:thread-1", "1", "op-one", "source-field", "Bluebird call")
    assert by[("assistant", "two meetings and a deploy")].speaker == "assistant"
    assert by[("system", "anything else?")].speaker == "assistant"
    assert by[("Op One", "what is on today")].speaker == "op-one"
    assert by[("kai", "a guest speaks")].speaker is None
    assert by[("kai", "a guest speaks")].speaker_how == "unattributed"
    keyed = [t for t in turns if t.turn_key == "m-9"][0]
    assert keyed.source_ref == "c-9" and keyed.conv_id == "voice:c-9"
    unkeyed = [t for t in turns if t.text == "what  is on today"][0]
    assert unkeyed.source_ref == "voice:2026-09-21"


# --- recordings ---------------------------------------------------------------------------------------------

def test_recording_reader_every_segment_and_label_rules(tmp_path, reg):
    make_recording(tmp_path / "rec", "2026-10-02-weekly", "rec-1", [
        (0.0, 2.5, "Pat Example", "morning all"),
        (2.0, 4.0, "SPEAKER_1", "hi"),
        (4.0, 6.0, "Op One", "lets start"),
        (6.0, 7.0, "Lee Sample", "ok"),
        (7.0, 8.0, "Robin Unknown", "a stranger"),
        (8.0, 9.0, "Unknown Speaker 2", "  "),
    ], title="Weekly sync")
    r = src.RecordingReader(tmp_path / "rec", reg)
    turns = [t for t in r if isinstance(t, src.Turn)]
    assert r.raw == 6 and dict(r.skips) == {"empty": 1}
    assert [(t.speaker_raw, t.map_to) for t in turns] == [
        ("Pat Example", "pat"), ("SPEAKER_1", None), ("Op One", "op-one"), ("Lee Sample", "lee"),
        ("Robin Unknown", None)]
    assert all(t.speaker is None and t.speaker_how == "unattributed" for t in turns)
    t0 = turns[0]
    assert (t0.source_ref, t0.turn_key, t0.conv_id, t0.title) == ("rec-1", "0:0", "recording:rec-1", "Weekly sync")
    assert t0.ts == "2026-10-02T15:00:00.000Z" and turns[1].ts == "2026-10-02T15:00:02.000Z"
    assert r.recordings == {"seen": 1, "no_segments": 0, "all_generic": 0, "diarized_flag": 1}


def test_recording_without_segments_and_all_generic_are_counted(tmp_path, reg):
    d = make_recording(tmp_path / "rec", "a", "rec-a", [(0, 1, "SPEAKER_0", "x"), (1, 2, "Unknown Speaker 1", "y")],
                       diarized=False)
    d2 = tmp_path / "rec" / "b"
    d2.mkdir()
    (d2 / "meta.json").write_text(json.dumps({"recording_id": "rec-b", "title": "t", "created_at": "2026-10-02T00:00:00Z"}))
    (d2 / "transcript.json").write_text(json.dumps({"transcript": "one long string"}))
    r = src.RecordingReader(tmp_path / "rec", reg)
    turns = [t for t in r if isinstance(t, src.Turn)]
    assert len(turns) == 2 and d.exists()
    assert r.recordings == {"seen": 2, "no_segments": 1, "all_generic": 1, "diarized_flag": 0}


def test_recording_text_change_moves_no_id(tmp_path, reg):
    make_recording(tmp_path / "a", "x", "rec-1", [(1.5, 2, "SPEAKER_0", "hello")])
    make_recording(tmp_path / "b", "x", "rec-1", [(1.5, 2, "SPEAKER_0", "hello!")])
    ia = [t for t in src.RecordingReader(tmp_path / "a", reg) if isinstance(t, src.Turn)][0]
    ib = [t for t in src.RecordingReader(tmp_path / "b", reg) if isinstance(t, src.Turn)][0]
    assert ia.quote_id == ib.quote_id and ia.turn_key == "0:1500"


# --- round 2: near-miss texts that must stay the operator's -------------------------------------------------

@pytest.mark.parametrize("text", [
    "the voice call went fine, nothing ended early",       # "Voice call ended" absent
    "we should not depend too much on the relay switch",  # "relay" starts past the first 30 chars
    "You are right, let's go",                            # not an agent prompt
    "decide on DEC-12 later",                             # too few digits for a decision id
    "msg_store is the tool name",                          # not a message id
    "YOU ARE DOING TOO MUCH",                              # shouting, not a spawn prompt
    "You are right, let's go",                             # no hyphenated seat name
    "[note] check the logs",                               # a bracket tag with no uppercase word or slash
    "[telegram] ship the release tonight",                 # telegram handling runs first
    "[IMAGE: /tmp/a.png] what is WRONG here",              # attachment handling runs first
    "please reply when you are ok with it",                # "reply ... ok" but not a probe shape
    "Read /tmp/agent-notes",                               # a bare pointer is its own row, see agent-pointer
    "AskUserQuestion is the tool name we discussed",       # mentioned, not invoked
    "# Notes for tomorrow",                                # a header, not in caps
    "[note] fyi the build is green",                       # a lowercase tag without shouting
    "You were right about the cache",                      # not a rotation notice
])
def test_near_misses_are_kept(text):
    assert src.clean_cli_text(text)[0] is None


# --- round 2: what the CLI reader records about EVERY user turn (skipped ones too) --------------------------

def test_cli_reader_records_every_user_turn_seen(tmp_path, reg):
    cli_file(tmp_path / "cli", "-work-x", SESSION, [
        cli_row("You are a memory extraction agent. Extract the facts of the day now", 1, ts="2026-08-24T08:00:00Z"),
        cli_row("ship it", 2, ts="2026-08-25T08:00:00Z"),
        cli_row([{"type": "tool_result", "tool_use_id": "t", "content": "x"}], 3, ts="2026-08-25T09:00:00Z")])
    r, turns = read_cli(tmp_path / "cli", reg)
    seen = {u: (h, ts, sk) for u, h, ts, sk in r.seen}
    assert len(seen) == 3 and min(ts for _, ts, _ in seen.values()) == "2026-08-24T08:00:00.000Z"
    assert seen[uid(1)][0] == qs.norm_hash("You are a memory extraction agent. Extract the facts of the day now")
    assert seen[uid(1)][2] is True and seen[uid(2)][2] is False
    assert seen[uid(2)][0] is None                                   # under 12 chars: too short to match on
    assert seen[uid(3)][0] is None                                   # a tool result has no typed text


def test_day_reader_keeps_only_rows_before_the_horizon(tmp_path, reg):
    write_jsonl(tmp_path / "day" / "2026-08-24.jsonl", [
        day_row("words from before the transcripts", ts="2026-08-23T23:59:59Z"),
        day_row("words on the horizon itself", ts="2026-08-24T08:00:00Z"),
        day_row("words after it", ts="2026-08-25T00:00:00Z")])
    r = src.CliDayReader(tmp_path / "day", reg, horizon="2026-08-24T08:00:00.000Z")
    turns = [t for t in r if isinstance(t, src.Turn)]
    assert [t.text for t in turns] == ["words from before the transcripts"]
    assert dict(r.skips) == {"after-horizon": 2}
    assert turns[0].raw_hash == qs.norm_hash("words from before the transcripts")


# --- round 2: secrets are cut before the id and the insert ---------------------------------------------------

def test_readers_redact_before_keying(tmp_path, reg):
    secret = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # pragma: allowlist secret (fake test fixture)
    cli_file(tmp_path / "cli", "-work-x", SESSION, [cli_row(f"use {secret} for the push", 1)])
    _, (t,) = read_cli(tmp_path / "cli", reg)
    assert t.text == "use [REDACTED:github] for the push" and t.meta["redacted"] == 1
    write_jsonl(tmp_path / "day" / "2026-08-01.jsonl", [day_row(f"use {secret} for the push")])
    (d,) = [x for x in src.CliDayReader(tmp_path / "day", reg) if isinstance(x, src.Turn)]
    assert secret not in d.turn_key and d.turn_key == qs.key_cli_day("seat-a", "2026-08-01", d.ts, d.text)[2]
    make_recording(tmp_path / "rec", "r", "rec-9", [(0, 1, "SPEAKER_0", f"the key is {secret}")])
    (rt,) = [x for x in src.RecordingReader(tmp_path / "rec", reg) if isinstance(x, src.Turn)]
    assert secret not in rt.text and rt.meta["redacted"] == 1



# --- round 3: the operator named in the third person (built from the alias set, never hard-coded) -----------

@pytest.mark.parametrize("text,machine", [
    ("per pat, the launch moves to friday", True),
    ("asked pat about the invoice and she agreed", True),
    ("Pat's directive is to ship now", True),
    ("pat confirmed the budget", True),
    ("PAT DIRECTIVE: freeze the branch", True),
    ("tell Pat Example the build is green", True),
    ("patrol the logs tonight", False),
    ("pat and I agreed on it", False),
    ("ship the release tonight", False),
])
def test_operator_third_person_from_the_alias_set(tmp_path, monkeypatch, text, machine):
    monkeypatch.setenv("QUOTES_OPERATOR", "op-one")
    monkeypatch.setenv("QUOTES_OPERATOR_ALIASES", "pat, Pat Example")
    make_registry(tmp_path / "o2", {}, [], {})
    reg2 = ql.Registry.load(tmp_path / "o2")
    got = src.clean_cli_text(text, operator_re=reg2.third_person_re)[0]
    assert (got == "operator-third-person") is machine, got


def test_without_aliases_the_third_person_rule_is_off(tmp_path, monkeypatch):
    monkeypatch.delenv("QUOTES_OPERATOR", raising=False)
    monkeypatch.delenv("QUOTES_OPERATOR_ALIASES", raising=False)
    make_registry(tmp_path / "o3", {}, [], {})
    r = ql.Registry.load(tmp_path / "o3")
    assert r.third_person_re is None                          # the literal "operator" alone never fires it
    assert src.clean_cli_text("per operator policy, ship it", operator_re=r.third_person_re)[0] is None
