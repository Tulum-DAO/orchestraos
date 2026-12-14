"""Which voice is Shaw (SPEC_which-voice-recovery.md): a call whose first ingest fails on attribution
gets one menu question in a batched questionnaire; Shaw's answer, bound to that transcript, becomes
the call's voice set and the call runs again. A daily alarm reports what nobody is asking about.

All names and data are synthetic."""
import dataclasses
import json
import os
import sqlite3
import sys

import pytest

from postcall import effects, extract, extractor, ledger, participants, pipeline, sources, voices

SHAW_LINE = "I'll send you the pricing deck by Friday, with the new numbers in it."
THEIR_LINE = "Sure. I will send the signed contract on Monday morning."

T3 = f"""# Synthetic

## Transcript

**SPEAKER_00** _[00:01]_
Thanks for making time today, I wanted to walk through the rollout plan and the open pricing questions.

**SPEAKER_01** _[00:20]_
{THEIR_LINE}

**SPEAKER_00** _[00:30]_
{SHAW_LINE}

**SPEAKER_02** _[00:45]_
Okay, noted.
"""


def mk(call_id="pocket:v1", content_hash="h1", transcript=T3, title="Synthetic Sync", when="2026-12-09T18:00:00Z"):
    return sources.Call(call_id=call_id, source="pocket", title=title, created_at=when, duration_s=900.0,
                        category="call-external", diarized=True, ingested=True, transcript=transcript,
                        content_hash=content_hash)


def item(quote, owner, text, counterpart="Dana Reyes"):
    return {"owner": owner, "kind": "commitment", "counterpart": counterpart, "action_type": "document_send",
            "operation": "send", "deliverable": text.lower(), "commitment_text": text, "timeframe": "",
            "quote": quote, "recurring": False}


RAW = {"shaw_label": "SPEAKER_00", "shaw_label_evidence": "",
       "items": [item(SHAW_LINE, "shaw", "Send the pricing deck with new numbers"),
                 item(THEIR_LINE, "participant", "Send the signed contract")]}


def extract_ok(raw=RAW):
    seen = []

    def run(call, existing=None):
        seen.append(call)
        return extract.Extraction(ok=True, raw=json.loads(json.dumps(raw)))
    run.seen = seen
    return run


@pytest.fixture
def led(tmp_path):
    return ledger.Ledger(str(tmp_path / "ledger.db"))


@pytest.fixture
def world():
    w = effects.Recorder()
    w.voice = {}
    return w


@pytest.fixture(autouse=True)
def names(monkeypatch):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Shaw Cole,Shaw")


def fail(led, call, world, ex=None):
    ex = ex or extract_ok()
    for _ in range(ledger.MAX_CALL_ATTEMPTS):
        pipeline.process(call, ledger=led, extractor=ex, effects=world)
    return ex


def ask(led, world, *calls):
    for c in calls:
        fail(led, c, world)
    asked = pipeline.plan_voice_questions(led, calls)
    led.run_pending(world)
    return asked


def sent_voiceq(world):
    return [e for e in world.sent if e.kind == "voiceq"]


# --- names and binding -------------------------------------------------------------------------------

def test_near_names_of_shaw():
    assert all(voices.near_shaw(n) for n in ("Sean", "Shawn", "Shaun", "Shon", "Shaw Cole"))
    assert not any(voices.near_shaw(n) for n in ("Dana Reyes", "Tom", "Alex", "Sanjay"))


def test_an_attendees_name_on_shaws_voice_does_not_eliminate():
    """Codex r1 #1: Pocket puts the attendee's name on Shaw, the attendee is SPEAKER_01. No self-intro,
    so no elimination: SPEAKER_01 must NOT be taken as Shaw."""
    t = T3.replace("**SPEAKER_00**", "**Dana Reyes**").replace("**SPEAKER_02** _[00:45]_\nOkay, noted.\n", "")
    raw = {**RAW, "shaw_label": "SPEAKER_01"}
    with pytest.raises(extract.AttributionError):
        extract.ground(mk(transcript=t), extract.Extraction(ok=True, raw=raw))


# --- failure bookkeeping and the question --------------------------------------------------------

def test_an_attribution_failure_keeps_its_kind_and_candidate_count(led, world):
    fail(led, mk(), world)
    row = led.call_row("pocket:v1")
    assert (row["status"], row["error_kind"], row["candidates"]) == ("failed_final", "attribution", 2)


def test_two_failed_calls_are_one_questionnaire_with_one_question_each(led, world):
    a, b = mk(), mk(call_id="pocket:v2", title="Second Sync", when="2026-12-10T18:00:00Z")
    assert ask(led, world, a, b) == ["pocket:v1", "pocket:v2"]
    (q,) = sent_voiceq(world)
    assert q.payload["title"] == "2 calls need you to pick your voice"
    assert q.payload["summary"].startswith("Decide by: ")
    assert "4 possible items stay untracked" in q.payload["summary"]
    assert [x["prompt"].split(",")[0] for x in q.payload["questions"]] == ["Synthetic Sync", "Second Sync"]
    rows = led.voice_rows()
    assert [(r["call_id"], r["q_n"], r["state"]) for r in rows] == [("pocket:v1", 1, "sent"), ("pocket:v2", 2, "sent")]
    assert pipeline.plan_voice_questions(led, [a, b]) == []          # never asked twice at one transcript


def test_each_question_has_its_recording_link_in_the_body(led, world):
    """gm 2026-12-13 (the owner asked for each recording's own link): the card body lists
    every call's Pocket link, numbered like its question; links in titles or prompts are not clickable."""
    a, b = mk(), mk(call_id="pocket:v2", title="Second Sync", when="2026-12-10T18:00:00Z")
    ask(led, world, a, b)
    (q,) = sent_voiceq(world)
    s = q.payload["summary"]
    assert "1. Synthetic Sync: https://app.heypocket.com/app/recordings/v1" in s
    assert "2. Second Sync: https://app.heypocket.com/app/recordings/v2" in s
    assert sources.recording_url("upload:x") is None


def test_voices_are_numbered_by_share_and_pocket_names_are_neutral(led, world):
    t = T3.replace("**SPEAKER_01**", "**Sean**")
    ask(led, world, mk(transcript=t))
    (q,) = sent_voiceq(world)
    labels = [o["label"] for o in q.payload["questions"][0]["menu"]["options"]]
    assert labels == ["1. Voice A", '2. Pocket guessed "Sean"', "3. Voice B", voices.WRITE_IN]
    assert not any("not" in l.lower() or "likely" in l.lower() or "you" in l.lower() for l in labels)
    detail = q.payload["questions"][0]["menu"]["options"][0]["detail"]
    assert "rollout plan" in detail and "% of words" in detail
    opts = json.loads(led.voice_rows()[0]["options_json"])
    assert opts["2"] == {"label": "Sean", "display": 'Pocket guessed "Sean"'}


def test_a_label_with_a_comma_keeps_its_number(led, world):
    t = T3.replace("**SPEAKER_01**", "**Reyes, Dana**")
    ask(led, world, mk(transcript=t))
    opts = json.loads(led.voice_rows()[0]["options_json"])
    assert voices.parse_answer("2", None, opts, ["SPEAKER_00", "Reyes, Dana", "SPEAKER_02"]) == ["Reyes, Dana"]


# --- answers ---------------------------------------------------------------------------------------

def answer(world, option_n=None, text=None, n=1, status="submitted"):
    (q,) = sent_voiceq(world)
    ext = world.find(q)
    world.voice[ext] = (status, {n: {"option_n": option_n, "answer_text": text, "final": True}})


def test_an_answer_reruns_the_call_with_shaws_voice(led, world):
    call = mk()
    ask(led, world, call)
    answer(world, option_n="1")
    pipeline.apply_voice_answers(led, world)
    row = led.call_row("pocket:v1")
    assert (row["status"], row["attempts"], row["error_kind"]) == ("pending", 0, None)
    assert led.voice_override("pocket:v1", "h1") == ("SPEAKER_00",)
    assert any(e.kind == "qack" for e in world.sent)
    ex = extract_ok()
    res = pipeline.process(call, ledger=led, extractor=ex, effects=world)
    assert res.status == "carded"
    assert {(i.owner, i.speaker) for i in res.items} == {("shaw", "SPEAKER_00"), ("participant", "SPEAKER_01")}
    assert ex.seen[0].shaw_labels == ("SPEAKER_00",)
    pipeline.apply_voice_answers(led, world)                         # a replay applies nothing again
    assert led.call_row("pocket:v1")["status"] == "carded"


def test_a_split_voice_write_in_uses_both_labels(led, world):
    call = mk()
    ask(led, world, call)
    answer(world, option_n="4", text="1 and 3")
    pipeline.apply_voice_answers(led, world)
    assert led.voice_override("pocket:v1", "h1") == ("SPEAKER_00", "SPEAKER_02")
    roster = participants.resolve(dataclasses.replace(call, shaw_labels=("SPEAKER_00", "SPEAKER_02")), RAW, [],
                                  shaw_emails=())
    assert roster.shaw_voices == {"SPEAKER_00", "SPEAKER_02"}
    assert "SPEAKER_02" not in roster.label_names


def test_an_unreadable_write_in_is_unresolved_and_alarmed(led, world):
    ask(led, world, mk())
    answer(world, option_n="4", text="the one who sounded tired")
    pipeline.apply_voice_answers(led, world)
    assert led.voice_rows()[0]["state"] == "unresolved"
    assert led.call_row("pocket:v1")["status"] == "failed_final"
    ids = pipeline.alarm(led, now=_at_local(9))
    assert ids and "unresolved" in _notice(led, ids[0])["body"]


def test_a_blank_answer_is_unanswered(led, world):
    ask(led, world, mk())
    answer(world)
    pipeline.apply_voice_answers(led, world)
    assert led.voice_rows()[0]["state"] == "unanswered"


def test_an_answer_for_an_older_transcript_is_never_applied(led, world):
    ask(led, world, mk())
    pipeline.process(mk(content_hash="h2"), ledger=led, extractor=extract_ok(), effects=world)   # re-diarized
    answer(world, option_n="1")
    pipeline.apply_voice_answers(led, world)
    assert led.voice_rows()[0]["state"] == "stale"
    assert led.voice_override("pocket:v1", "h1") is None and led.voice_override("pocket:v1", "h2") is None


def test_an_applied_answer_never_relabels_a_new_transcript(led, world):
    """Codex r3: Shaw picked SPEAKER_00 at h1; at h2 SPEAKER_00 is the counterpart. The old answer must
    not make the counterpart's promise Shaw's."""
    ask(led, world, mk())
    answer(world, option_n="1")
    pipeline.apply_voice_answers(led, world)
    swapped = T3.replace("**SPEAKER_00**", "**TMP**").replace("**SPEAKER_01**", "**SPEAKER_00**").replace(
        "**TMP**", "**SPEAKER_01**")
    raw = {**RAW, "items": [item(THEIR_LINE, "shaw", "Send the signed contract")]}
    res = pipeline.process(mk(content_hash="h2", transcript=swapped), ledger=led, extractor=extract_ok(raw),
                           effects=world)
    assert res.status == "failed_retry" and not res.items


# --- send-time check, quiet hours, obsolete -----------------------------------------------------

def test_a_call_that_went_through_before_the_send_is_left_out(led, world):
    call = mk()
    fail(led, call, world)
    pipeline.plan_voice_questions(led, [call])
    led.set_call_status("pocket:v1", "recorded", content_hash="h1")    # processed by another path meanwhile
    led.run_pending(world)
    assert sent_voiceq(world) == []
    assert [e["state"] for e in led.effects() if e["kind"] == "voiceq"] == ["obsolete"]
    assert led.voice_rows()[0]["state"] == "obsolete"


def test_quiet_hours_hold_the_questionnaire(led, world, monkeypatch):
    world.throttled = True
    call = mk()
    fail(led, call, world)
    pipeline.plan_voice_questions(led, [call])
    monkeypatch.setattr(ledger, "_throttle_now", lambda: "2026-12-02T08:00:00+00:00")   # 03:00 local
    led.run_pending(world)
    assert sent_voiceq(world) == []
    monkeypatch.setattr(ledger, "_throttle_now", lambda: "2026-12-02T13:00:00+00:00")   # 08:00 local
    led = ledger.Ledger(led.path)
    led.run_pending(world)
    assert len(sent_voiceq(world)) == 1


def test_a_sent_question_for_a_call_that_went_through_is_ignored_then_retired(led, world):
    ask(led, world, mk())
    led.voice_obsolete("pocket:v1")
    pipeline.apply_voice_answers(led, world)
    assert any(e.kind == "retire" and e.payload["reason"] == "no longer needed" for e in world.sent)


# --- grounding -----------------------------------------------------------------------------------

def test_a_quote_said_by_two_voices_is_dropped():
    t = T3.replace("Okay, noted.", "Sure! I will send the signed contract on Monday morning.")
    stats = {}
    items = extract.ground(dataclasses.replace(mk(transcript=t), shaw_labels=("SPEAKER_00",)),
                           extract.Extraction(ok=True, raw=RAW), stats)
    assert [i.owner for i in items] == ["shaw"] and stats["dropped"] == 1


def test_answered_labels_must_be_in_the_transcript():
    with pytest.raises(extract.AttributionError):
        extract.ground(dataclasses.replace(mk(), shaw_labels=("SPEAKER_09",)), extract.Extraction(ok=True, raw=RAW))


def test_the_extractor_is_told_which_voice_is_shaw():
    prompt, _ = extractor.build_prompt(T3, None, ("SPEAKER_00", "SPEAKER_02"))
    assert "SHAW HAS CONFIRMED WHICH VOICE IS HIS on this recording: SPEAKER_00, SPEAKER_02" in prompt
    assert "CONFIRMED WHICH VOICE" not in extractor.build_prompt(T3)[0]


# --- the daily alarm and the backlog ------------------------------------------------------------

def _at_local(hour):
    import datetime as dt
    from zoneinfo import ZoneInfo
    tz = sources.shaw_location()["tz"]
    return dt.datetime(2026, 12, 14, hour, 5, tzinfo=ZoneInfo(tz)).timestamp()


def _notice(led, eid):
    return next(json.loads(e["payload_json"]) for e in led.effects() if e["effect_id"] == eid)


def test_the_alarm_runs_once_a_day_after_eight(led, world):
    pipeline.process(mk(), ledger=led, effects=world,
                     extractor=lambda c, existing=None: extract.Extraction(ok=False, raw=None, error="timeout"))
    for _ in range(2):
        pipeline.process(mk(), ledger=led, effects=world,
                         extractor=lambda c, existing=None: extract.Extraction(ok=False, raw=None, error="timeout"))
    assert pipeline.alarm(led, now=_at_local(7)) == []
    ids = pipeline.alarm(led, now=_at_local(9))
    assert [i.rsplit(":", 1)[1] for i in ids] == ["postcall-dev", "gm"]
    assert "pocket:v1: failed_final (extractor), nobody asked" in _notice(led, ids[0])["body"]
    assert pipeline.alarm(led, now=_at_local(11)) == []


def test_the_alarm_is_silent_while_shaw_is_being_asked(led, world):
    ask(led, world, mk())
    assert pipeline.alarm(led, now=_at_local(9)) == []


def test_the_backlog_gets_one_more_extraction_then_one_question(led, world):
    call = mk()
    fail(led, call, world)
    with sqlite3.connect(led.path) as c:                               # as before error kinds were kept
        c.execute("UPDATE calls SET error_kind=NULL, candidates=NULL")
    assert led.rearm_for_voice_backfill() == ["pocket:v1"]
    ex = extract_ok()
    pipeline.process(call, ledger=led, extractor=ex, effects=world)
    assert len(ex.seen) == 1
    row = led.call_row("pocket:v1")
    assert (row["status"], row["error_kind"], row["candidates"]) == ("failed_final", "attribution", 2)
    assert pipeline.plan_voice_questions(led, [call]) == ["pocket:v1"]


# --- live: the real approval CLI against the fenced scratch DB --------------------------------------

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def test_live_files_one_questionnaire_and_reads_a_menu_and_write_in_answer(led, request, monkeypatch):
    cli = os.path.join(REPO, "scripts", "approval.py")
    request.node.postcall_allow_argv = [[sys.executable, cli]]
    monkeypatch.setenv("POSTCALL_APPROVAL_CLI", cli)
    live = effects.adapter_for("live")
    a, b = mk(), mk(call_id="pocket:v2", title="Second Sync")
    for c in (a, b):
        fail(led, c, effects.Recorder())
    pipeline.plan_voice_questions(led, [a, b])
    led.run_pending(live)
    (e,) = [e for e in led.effects() if e["kind"] == "voiceq"]
    qid = e["external_id"]
    assert e["state"] == "confirmed" and qid.startswith("qnr_")
    with sqlite3.connect(os.environ["APPROVAL_DB_PATH"]) as c:
        title, op_key = c.execute("SELECT title, op_key FROM questionnaires WHERE id=?", (qid,)).fetchone()
        menus = [json.loads(m) for (m,) in c.execute("SELECT menu FROM questionnaire_questions WHERE qnr_id=? "
                                                     "ORDER BY n", (qid,))]
        assert (title, op_key) == ("2 calls need you to pick your voice", e["effect_id"])
        assert [o.get("input_kind") for o in menus[0]["options"]][-1] == "free_text"
        c.execute("UPDATE questionnaires SET status='submitted' WHERE id=?", (qid,))
        c.execute("INSERT INTO questionnaire_answers(qnr_id, n, option_n, answer_text, state, updated_at) "
                  "VALUES (?, 1, '1', NULL, 'final', 'now'), (?, 2, '4', '1 & 3', 'final', 'now')", (qid, qid))
    status, answers = live.voice_answers(qid)
    assert status == "submitted" and answers[2]["answer_text"] == "1 & 3"
    request.node.postcall_allow_argv = []                               # the qack CLI is not exercised here
    monkeypatch.setattr(live, "send", lambda eff: f"qack-{qid}")
    pipeline.apply_voice_answers(led, live)
    assert led.voice_override("pocket:v1", "h1") == ("SPEAKER_00",)
    assert led.voice_override("pocket:v2", "h1") == ("SPEAKER_00", "SPEAKER_02")


# --- codex #911 r1 -------------------------------------------------------------------------------

def test_a_confirmed_batch_with_requests_left_planned_is_healed_and_applied(led, world):
    """A crash between the confirm and the request update (before they were one transaction)."""
    call = mk()
    ask(led, world, call)
    with sqlite3.connect(led.path) as c:
        c.execute("UPDATE voice_requests SET state='planned'")
    answer(world, option_n="1")
    pipeline.apply_voice_answers(led, world)
    assert led.voice_override("pocket:v1", "h1") == ("SPEAKER_00",)


def test_the_sweep_can_hold_voice_questions_until_calls_are_loaded(led, world):
    call = mk()
    fail(led, call, world)
    pipeline.plan_voice_questions(led, [call])
    led.defer_kinds = {"voiceq"}
    led.run_pending(world)
    assert sent_voiceq(world) == []
    led.defer_kinds = set()
    led.run_pending(world)
    assert len(sent_voiceq(world)) == 1


def test_write_ins_naming_whole_labels():
    opts = {"1": {"label": "SPEAKER_00", "display": "Voice A"}, "2": {"label": "Noah", "display": 'Pocket guessed "Noah"'}}
    labels = ["SPEAKER_00", "Noah", "Reyes, Dana"]
    assert voices.parse_answer("3", "Reyes, Dana", opts, labels) == ["Reyes, Dana"]
    assert voices.parse_answer("3", "Noah", opts, labels) == ["Noah"]
    assert voices.parse_answer("3", "voice A and Noah", opts, labels) == ["SPEAKER_00", "Noah"]
    assert voices.parse_answer("3", "No. 1", opts, labels) == ["SPEAKER_00"]


def test_a_half_planned_alarm_gets_its_other_notice_on_replay(led, world):
    for _ in range(ledger.MAX_CALL_ATTEMPTS):
        pipeline.process(mk(), ledger=led, effects=world,
                         extractor=lambda c, existing=None: extract.Extraction(ok=False, raw=None, error="timeout"))
    ids = pipeline.alarm(led, now=_at_local(9))
    with sqlite3.connect(led.path) as c:
        c.execute("DELETE FROM effects WHERE effect_id=?", (ids[1],))
    assert pipeline.alarm(led, now=_at_local(10)) == ids
    assert {e["effect_id"] for e in led.effects() if e["kind"] == "notice"} == set(ids)


# --- codex #911 r2 -------------------------------------------------------------------------------

def test_a_question_waits_while_its_transcript_was_not_loaded_this_sweep(led, world):
    call = mk()
    fail(led, call, world)
    pipeline.plan_voice_questions(led, [call])
    led.voice_seen = {}                                                 # still syncing: not loaded
    led.run_pending(world)
    assert sent_voiceq(world) == []
    assert [e["state"] for e in led.effects() if e["kind"] == "voiceq"] == ["planned"]
    led.voice_seen = {"pocket:v1": "h1"}
    led.run_pending(world)
    assert len(sent_voiceq(world)) == 1


def test_a_call_whose_every_item_is_ambiguous_reaches_the_alarm_once(led, world):
    t = T3.replace("Okay, noted.", "Sure! I will send the signed contract on Monday morning.")
    raw = {"shaw_label": "SPEAKER_00", "shaw_label_evidence": "", "items": [item(THEIR_LINE, "participant",
                                                                                 "Send the signed contract")]}
    call = dataclasses.replace(mk(transcript=t), shaw_labels=())
    res = pipeline.process(call, ledger=led, extractor=extract_ok(raw), effects=world)
    assert res.status == "failed_retry"         # no proof of Shaw's label: asked first, as any call
    # with Shaw proven by name, the ambiguous item is the only one: no card, but alarmed.
    named = T3.replace("**SPEAKER_00**", "**Shaw Cole**").replace("Okay, noted.",
                                                                  "Sure! I will send the signed contract on Monday morning.")
    raw2 = {**raw, "shaw_label": "Shaw Cole"}
    res = pipeline.process(mk(call_id="pocket:v3", transcript=named), ledger=led, extractor=extract_ok(raw2),
                           effects=world)
    assert res.status == "no_card" and led.call_row("pocket:v3")["error_kind"] == "dropped"
    ids = pipeline.alarm(led, now=_at_local(9))
    assert "pocket:v3: no card, every item dropped" in _notice(led, ids[0])["body"]
    with sqlite3.connect(led.path) as c:
        c.execute("DELETE FROM effects WHERE kind='notice'")
    assert "pocket:v3" not in json.dumps([_notice(led, i) for i in pipeline.alarm(led, now=_at_local(10))])


# --- codex #911 r3 -------------------------------------------------------------------------------

def test_a_changed_transcript_in_a_batch_never_holds_back_the_other_calls(led, world):
    a, b = mk(), mk(call_id="pocket:v2", title="Second Sync")
    for c in (a, b):
        fail(led, c, world)
    pipeline.plan_voice_questions(led, [a, b])
    led.voice_seen = {"pocket:v1": "h2", "pocket:v2": "h1"}           # A loaded, at a new transcript
    led.run_pending(world)
    (q,) = sent_voiceq(world)
    assert [x["prompt"].split(",")[0] for x in q.payload["questions"]] == ["Second Sync"]
    assert {r["call_id"]: r["state"] for r in led.voice_rows()} == {"pocket:v1": "obsolete", "pocket:v2": "sent"}


def test_a_question_held_over_a_day_reaches_the_alarm(led, world):
    call = mk()
    fail(led, call, world)
    pipeline.plan_voice_questions(led, [call])
    with sqlite3.connect(led.path) as c:
        c.execute("UPDATE voice_requests SET created_at='2026-12-01T00:00:00+00:00'")
    ids = pipeline.alarm(led, now=_at_local(9))
    assert "planned over 24 h ago and still not sent" in _notice(led, ids[0])["body"]


# --- names Shaw filled in himself (gm msg_fa411175) -----------------------------------------------------

NAMED = T3.replace("**SPEAKER_00**", "**Shaw Cole**").replace("**SPEAKER_01**", "**Dana Reyes**")
WRONG_CLAIM = {**RAW, "shaw_label": "SPEAKER_02"}


def owner_labeled(call):
    return dataclasses.replace(call, owner_labeled=True)


def test_an_owner_edited_call_with_his_full_name_needs_no_voice_question(led, world):
    """Edited in Pocket + a label that is exactly his configured full name: that label is Shaw, even
    when the extractor claims another voice, and nobody asks."""
    call = owner_labeled(mk(transcript=NAMED))
    for _ in range(ledger.MAX_CALL_ATTEMPTS):
        pipeline.process(call, ledger=led, extractor=extract_ok(WRONG_CLAIM), effects=world)
    assert led.call_row("pocket:v1")["status"] not in ("failed_final", "failed_retry")
    assert pipeline.plan_voice_questions(led, [call]) == []


def test_his_full_name_without_an_edit_marker_is_still_asked(led, world):
    """No edit marker: the full name may be Pocket's own owner-name guess, so the normal flow asks."""
    call = mk(transcript=NAMED)
    fail(led, call, world, extract_ok(WRONG_CLAIM))
    assert led.call_row("pocket:v1")["status"] == "failed_final"
    assert pipeline.plan_voice_questions(led, [call]) == ["pocket:v1"]


def test_a_near_name_on_an_edited_call_is_still_asked(led, world):
    """"Sean" is a guess even on an edited recording: only his exact full name is trusted."""
    call = owner_labeled(mk(transcript=NAMED.replace("**Shaw Cole**", "**Sean**")))
    fail(led, call, world, extract_ok(WRONG_CLAIM))
    assert led.call_row("pocket:v1")["status"] == "failed_final"
    assert pipeline.plan_voice_questions(led, [call]) == ["pocket:v1"]


def test_every_label_carrying_his_name_is_his_on_an_edited_call():
    """Pocket can split him in two ("Shaw Cole" + "Shaw"): both are his voice, neither is a person."""
    t = NAMED.replace("**SPEAKER_02**", "**Shaw**")
    assert pipeline.owner_shaw_labels(owner_labeled(mk(transcript=t))) == ("Shaw Cole", "Shaw")
    assert pipeline.owner_shaw_labels(mk(transcript=t)) == ()
    # a short form alone ("Shaw") is not his full name: the normal flow decides
    alone = NAMED.replace("**Shaw Cole**", "**Shaw**")
    assert pipeline.owner_shaw_labels(owner_labeled(mk(transcript=alone))) == ()


def test_the_edit_marker_and_the_labeled_tag_come_from_meta(tmp_path):
    def load(**meta):
        d = tmp_path / str(len(list(tmp_path.iterdir())))
        d.mkdir()
        (d / "meta.json").write_text(json.dumps({"recording_id": "r", **meta}))
        (d / "transcript.md").write_text(NAMED)
        return sources.load_pocket(str(d)).owner_labeled
    assert load(owner_edited_at="2026-12-13T23:17:48+00:00") is True
    assert load(tags=["Labeled"]) is True
    assert load(tags=["ad"]) is False and load() is False


# --- "disregard" and "I labelled it in Pocket" (gm msg_8119f1c0) -------------------------------------------

def _set_updated(led, iso):
    with sqlite3.connect(led.path) as c:
        c.execute("UPDATE voice_requests SET updated_at=?", (iso,))


@pytest.mark.parametrize("text", ["disregard", "Dismiss", "ignore this", "never mind.", "nevermind"])
def test_a_dismissal_closes_the_question_without_a_voice_or_an_alarm(led, world, text):
    call = mk()
    ask(led, world, call)
    answer(world, text=text)
    pipeline.apply_voice_answers(led, world)
    assert led.voice_rows()[0]["state"] == "dismissed"
    assert led.call_row("pocket:v1")["status"] == "failed_final"        # no voice change, no rerun
    assert any(e.kind == "qack" for e in world.sent)
    assert pipeline.plan_voice_questions(led, [call]) == []             # never asked again
    assert pipeline.alarm(led, now=_at_local(9)) == []


@pytest.mark.parametrize("text", ["I've just diarized each of these recordings", "already labeled it in Pocket",
                                  "I labelled the speakers in pocket", "diarised", "Diarized now",
                                  "labeled in Pocket", "diarized them all"])
def test_labelled_in_pocket_waits_for_the_new_transcript_quietly(led, world, text):
    ask(led, world, mk())
    answer(world, text=text)
    pipeline.apply_voice_answers(led, world)
    assert led.voice_rows()[0]["state"] == "pocket_labeled"
    _set_updated(led, "2026-12-14T12:00:00+00:00")
    assert pipeline.alarm(led, now=_at_local(9)) == []                  # the Pocket edit is on its way


def test_labelled_in_pocket_with_no_new_transcript_after_a_day_is_alarmed(led, world):
    ask(led, world, mk())
    answer(world, text="I already diarized it in Pocket")
    pipeline.apply_voice_answers(led, world)
    _set_updated(led, "2026-12-12T12:00:00+00:00")
    ids = pipeline.alarm(led, now=_at_local(9))
    assert ids and "labelled in Pocket, but no new transcript" in _notice(led, ids[0])["body"]


def test_a_voice_write_in_is_not_mistaken_for_a_dismissal():
    opts = {"1": {"label": "SPEAKER_00", "display": "Voice A"}, "2": {"label": "Dana", "display": 'Pocket guessed "Dana"'}}
    assert voices.answer_intent("Voice A") is None
    assert voices.answer_intent("ignore voice B, I am A") is None
    assert voices.answer_intent("the labeled one is me: A") is None
    assert voices.answer_intent("labeled: A") is None and voices.answer_intent("diarized wrong, I am B") is None
    assert voices.parse_answer(None, "Voice A", opts, ["SPEAKER_00", "Dana"]) == ["SPEAKER_00"]


@pytest.mark.parametrize("text,state", [("disregard", "dismissed"), ("I labelled it in Pocket", "pocket_labeled")])
def test_the_write_in_box_reads_the_same_intents(led, world, text, state):
    """Grok #926: text typed in the write-in box arrives with the write-in's own number (4 here)."""
    ask(led, world, mk())
    answer(world, option_n="4", text=text)
    pipeline.apply_voice_answers(led, world)
    assert led.voice_rows()[0]["state"] == state


def test_a_menu_pick_wins_over_the_text(led, world):
    ask(led, world, mk())
    answer(world, option_n="1", text="disregard")
    pipeline.apply_voice_answers(led, world)
    assert led.voice_override("pocket:v1", "h1") == ("SPEAKER_00",)
