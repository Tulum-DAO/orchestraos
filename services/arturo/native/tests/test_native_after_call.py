"""What happens to a call's ask after the hang-up.

Field case (a call, 12-04): the caller asked a yes/no status question; Arturo said "I'll check that", ran three
tools, said "On it:" and the call ended. No answer came, in the call or after, and the one tool still running
(a 909-agent list) landed in the caller's chat whole, as 52 KB of text."""
import asyncio
import json
import sqlite3

from services.arturo.native import server as srv
from services.arturo.native.tests.test_native import (FakeExecutor, _client, _fence, _run,  # noqa: F401 — _fence:
                                                      _server)                               # autouse, temp tree
from services.arturo.native.tests.test_native_tool_receipt import _call, _tool_request

BIG = "Agents (909 registered, 99 running):\n" + "\n".join(f"  seat-{i}: dev for x — RUNNING (idle)" for i in range(909))


def _thread_rows(tmp_path, tid):
    db = tmp_path / "orch" / "state" / "arturo" / "threads.db"
    return sqlite3.connect(db).execute("SELECT role, content, meta FROM turns WHERE thread_id = ?", (tid,)).fetchall()


def test_a_result_that_lands_after_the_hang_up_is_one_short_line_never_the_raw_output(tmp_path, monkeypatch):
    ex = FakeExecutor(reply=lambda name, args: BIG, delay=2.5)

    async def script(ws, p):
        p.push({"type": "session.started"})
        await asyncio.sleep(0.2)
        _tool_request(p, "call_L", "remember_note")
        await asyncio.sleep(srv.DETACH_AFTER_S + 0.4)                  # handed over; then the caller hangs up

    async def go():
        s = _server(tmp_path, monkeypatch, executor=ex)
        s.page_thread_loader = lambda tid, principal: ""
        s.page_feed_factory = lambda tid, principal=None: None
        c = await _client(s)
        try:
            await _call(c, script, start={"type": "start", "thread": "web_aftercl"})
            await asyncio.sleep(2.0)                                     # the tool finishes after the call ended
        finally:
            await c.close()
    _run(go())
    rows = _thread_rows(tmp_path, "web_aftercl")
    assert len(rows) == 1, rows
    role, content, meta = rows[0]
    assert role == "assistant" and content.startswith("After the call, remember_note"), content[:120]
    assert "Agents (909 registered, 99 running)" in content                 # its first line: the gist
    assert len(content) <= srv.AFTER_CALL_LINE_MAX + 40, len(content)
    assert "seat-500" not in content
    assert json.loads(meta)["kind"] == "after_call"


# ---- the miss ledger: every call that ends with the ask unanswered leaves a row -----------------------------------

def test_fillers_are_not_answers():
    for said in ["On it:", "Good question. I'll check that.", "Let me check that for you. On it.", "Hmm. One sec.", ""]:
        assert srv.only_fillers(said), said
    for said in ["Yes, WhatsApp intake is running.", "I'll check that. It's running, last pull at 2:09."]:
        assert not srv.only_fillers(said), said


def test_a_call_that_ends_on_on_it_is_a_miss():
    row = srv.miss_row("vc_x", ask="are we still running intake on WhatsApp messages",
                       said_after="Good question. I'll check that. On it:", tools=["knowledge", "list_agents"],
                       still_running=["list_agents"], claims_withdrawn=0, now=1796400000)
    assert row["call_id"] == "vc_x" and row["ask"].startswith("are we still running intake")
    assert row["what_ran"] == ["knowledge", "list_agents (still running at hang-up)"]
    assert row["outcome"] == "no answer before the call ended; final line 'On it:'"
    assert "a tool was still running at hang-up: list_agents" in row["why"]
    assert row["ts"] == "2026-12-04T16:00:00Z" and row["filed_by"] == "native"


def test_an_answered_call_is_not_a_miss():
    assert srv.miss_row("vc_y", ask="is it running", said_after="Yes, it's running.", tools=["pipeline_status"],
                        still_running=[], claims_withdrawn=0, now=1) is None


def test_a_withdrawn_claim_alone_is_a_miss():
    row = srv.miss_row("vc_z", ask="did you send it", said_after="Yes, it's done.", tools=[], still_running=[],
                       claims_withdrawn=2, now=1)
    assert row and "2 replies withdrawn by the claim gate" in row["why"]


def test_replay_the_on_it_call_writes_a_ledger_row_and_mails_one_line(tmp_path, monkeypatch):
    mailed = []
    monkeypatch.setattr(srv, "_mail_miss", lambda row: mailed.append(row))
    monkeypatch.setenv(srv.MISS_MAIL_TO_ENV, "manager")

    async def script(ws, p):
        p.push({"type": "session.started"})
        await asyncio.sleep(0.2)
        p.push({"type": "session.input_transcript.delta", "delta": "are we still running intake on WhatsApp messages"})
        await asyncio.sleep(0.2)
        p.push({"type": "session.output_transcript.delta", "delta": "Good question. I'll check that."})
        await asyncio.sleep(0.2)
        p.push({"type": "session.output_transcript.delta", "delta": " On it:"})
        await asyncio.sleep(0.3)                                       # ... and the caller hangs up

    async def go():
        s = _server(tmp_path, monkeypatch)
        s.page_thread_loader = lambda tid, principal: ""
        s.page_feed_factory = lambda tid, principal=None: None
        c = await _client(s)
        try:
            await _call(c, script, start={"type": "start", "thread": "web_missrow"})
            await asyncio.sleep(0.5)
        finally:
            await c.close()
    _run(go())
    rows = [json.loads(l) for l in (tmp_path / "orch" / "state" / "arturo-misses.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["ask"] == "are we still running intake on WhatsApp messages", rows
    assert rows[0]["outcome"].startswith("no answer before the call ended")
    assert mailed and mailed[0]["call_id"] == rows[0]["call_id"]


def test_the_miss_mail_is_opt_in_so_a_test_never_mails_the_fleet(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(srv, "_mail_miss", lambda row: sent.append(row))
    monkeypatch.setenv(srv.MISSES_ENV, str(tmp_path / "m.jsonl"))
    monkeypatch.delenv(srv.MISS_MAIL_TO_ENV, raising=False)
    srv.record_miss({"call_id": "c1", "ask": "x", "why": "y"})
    assert sent == [] and (tmp_path / "m.jsonl").read_text().count("\n") == 1
    monkeypatch.setenv(srv.MISS_MAIL_TO_ENV, "manager")
    srv.record_miss({"call_id": "c2", "ask": "x", "why": "y"})
    assert [r["call_id"] for r in sent] == ["c2"]
    assert "ARTURO_MISS_MAIL_TO" in (srv.Path(srv.__file__).parent / "run.sh").read_text()   # the live service mails


# ---- the ask is answered after the hang-up, in the call's thread -------------------------------------------------

def _on_it_call(tmp_path, monkeypatch, answer, thread="web_answer1", tool=None, ex=None, said=" On it:",
                prefix="Good question. I'll check that.", notify=None):
    asked = []

    async def script(ws, p):
        p.push({"type": "session.started"})
        await asyncio.sleep(0.2)
        p.push({"type": "session.input_transcript.delta", "delta": "are we still running intake on WhatsApp messages"})
        await asyncio.sleep(0.2)
        if tool:
            _tool_request(p, "call_T", tool)
            await asyncio.sleep(srv.DETACH_AFTER_S + 0.4)
        p.push({"type": "session.output_transcript.delta", "delta": prefix + said})
        await asyncio.sleep(0.3)

    async def go():
        s = _server(tmp_path, monkeypatch, executor=ex)
        s.page_thread_loader = lambda tid, principal: ""
        s.page_feed_factory = lambda tid, principal=None: None
        s.after_call_answer = lambda ask, thread_id, principal: (asked.append((ask, thread_id, principal)), answer)[1]
        s.after_call_notify = notify
        c = await _client(s)
        try:
            await _call(c, script, start={"type": "start", "thread": thread})
            await asyncio.sleep(3.0)
        finally:
            await c.close()
    _run(go())
    return asked


def test_an_ask_left_on_on_it_is_answered_in_the_calls_thread(tmp_path, monkeypatch):
    asked = _on_it_call(tmp_path, monkeypatch, "Yes: WhatsApp intake is running, last pull 2:09 PM.")
    assert asked == [("are we still running intake on WhatsApp messages", "web_answer1", "fleet")], asked
    rows = _thread_rows(tmp_path, "web_answer1")
    assert [r[1] for r in rows] == ["After the call: Yes: WhatsApp intake is running, last pull 2:09 PM."], rows
    assert json.loads(rows[0][2])["kind"] == "after_call_answer"


def test_an_answered_call_is_not_answered_again(tmp_path, monkeypatch):
    asked = _on_it_call(tmp_path, monkeypatch, "unused", prefix="", said="The last WhatsApp pull was at 2:09.")
    db = tmp_path / "orch" / "state" / "arturo" / "threads.db"
    assert asked == [] and (not db.exists() or not _thread_rows(tmp_path, "web_answer1"))


def test_a_late_result_after_the_answer_is_superseded_not_posted(tmp_path, monkeypatch):
    ex = FakeExecutor(reply=lambda name, args: BIG, delay=4.0)
    _on_it_call(tmp_path, monkeypatch, "Yes, it's running.", thread="web_answer2", tool="remember_note", ex=ex)
    rows = _thread_rows(tmp_path, "web_answer2")
    assert [r[1] for r in rows] == ["After the call: Yes, it's running."], rows


def test_no_answer_and_no_line_when_the_answerer_fails(tmp_path, monkeypatch):
    def boom(ask, thread_id, principal):
        raise RuntimeError("brain down")
    asked = []

    async def script(ws, p):
        p.push({"type": "session.started"})
        await asyncio.sleep(0.2)
        p.push({"type": "session.input_transcript.delta", "delta": "is it running"})
        p.push({"type": "session.output_transcript.delta", "delta": "On it:"})
        await asyncio.sleep(0.3)

    async def go():
        s = _server(tmp_path, monkeypatch)
        s.page_thread_loader = lambda tid, principal: ""
        s.page_feed_factory = lambda tid, principal=None: None
        s.after_call_answer = boom
        c = await _client(s)
        try:
            await _call(c, script, start={"type": "start", "thread": "web_answer3"})
            await asyncio.sleep(1.0)
        finally:
            await c.close()
    _run(go())                                          # no crash, no half line; the ledger row stands
    assert not (tmp_path / "orch" / "state" / "arturo" / "threads.db").exists() or not _thread_rows(tmp_path, "web_answer3")


# ---- the posted answer reaches the operator's phone: a thread line has no push, so Telegram carries it ------------

def test_the_posted_answer_is_sent_to_the_operator_once(tmp_path, monkeypatch, caplog):
    sent = []
    caplog.set_level("INFO")
    _on_it_call(tmp_path, monkeypatch, "Yes, it's running.", thread="web_notify1",
                notify=lambda text: (sent.append(text), True)[1])
    assert sent == ["After the call: Yes, it's running."], sent
    assert "AFTER-CALL-NOTIFY telegram" in caplog.text


def test_a_failed_send_keeps_the_thread_line_and_says_so(tmp_path, monkeypatch, caplog):
    def down(text):
        raise OSError("no network")
    caplog.set_level("INFO")
    _on_it_call(tmp_path, monkeypatch, "Yes, it's running.", thread="web_notify2", notify=down)
    assert [r[1] for r in _thread_rows(tmp_path, "web_notify2")] == ["After the call: Yes, it's running."]
    assert "AFTER-CALL-NOTIFY telegram_failed" in caplog.text


def test_nothing_is_sent_when_nothing_was_posted(tmp_path, monkeypatch):
    sent = []
    _on_it_call(tmp_path, monkeypatch, "", thread="web_notify3", notify=lambda text: (sent.append(text), True)[1])
    assert sent == []


def test_another_callers_answer_never_goes_to_the_operators_telegram(tmp_path, monkeypatch, caplog):
    from services.arturo.native.tests import test_native as tn
    monkeypatch.setitem(tn.HDRS, "X-Arturo-Principal", "owner:guest1")
    sent = []
    caplog.set_level("INFO")
    _on_it_call(tmp_path, monkeypatch, "Yes, it's running.", thread="web_notify4",
                notify=lambda text: (sent.append(text), True)[1])
    assert [r[1] for r in _thread_rows(tmp_path, "web_notify4")] == ["After the call: Yes, it's running."]
    assert sent == [] and "AFTER-CALL-NOTIFY not_operator" in caplog.text


def test_the_live_service_sends_by_tg_notify_and_a_test_server_sends_nothing(tmp_path, monkeypatch):
    assert _notify_of(tmp_path, monkeypatch, None) is None
    assert _notify_of(tmp_path, monkeypatch, "1") is srv._telegram_after_call
    ran = []

    class Done:
        returncode = 0
    assert srv._telegram_after_call("After the call: yes.", run=lambda argv, **k: (ran.append(argv), Done())[1])
    assert ran[0][:2] == ["bash", str(srv.TG_NOTIFY)] and ran[0][-1] == "After the call: yes."
    assert srv.TG_NOTIFY.name == "tg-notify.sh" and srv.TG_NOTIFY.exists()
    Done.returncode = 1
    assert not srv._telegram_after_call("x", run=lambda argv, **k: Done())


def _notify_of(tmp_path, monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv(srv.AFTER_CALL_ANSWER_ENV, raising=False)
    else:
        monkeypatch.setenv(srv.AFTER_CALL_ANSWER_ENV, flag)
    return srv.NativeServer(tmp_path / "native").after_call_notify


# ---- review round 1 ------------------------------------------------------------------------------------------------

def test_a_withdrawn_utterance_is_no_answer_even_its_first_words():
    assert srv.unsay("I have ", "I have ") == ""
    assert srv.unsay("Sure. I have ", "I have ") == "Sure. "
    assert srv.unsay("have ", "I have ") == ""                   # the ask came mid-utterance
    assert srv.unsay("Yes, it's running.", "") == "Yes, it's running."


def test_a_call_whose_only_reply_was_withdrawn_mid_stream_is_answered_after(tmp_path, monkeypatch):
    asked = _on_it_call(tmp_path, monkeypatch, "Not yet: nothing was sent.", thread="web_withdrawn",
                        prefix="I have ", said="sent it to them.")
    assert asked and asked[0][0] == "are we still running intake on WhatsApp messages", asked
    assert [r[1] for r in _thread_rows(tmp_path, "web_withdrawn")] == ["After the call: Not yet: nothing was sent."]


def test_a_ledger_that_cannot_be_written_still_lets_the_answer_run(tmp_path, monkeypatch):
    def full(row):
        raise OSError("disk full")
    monkeypatch.setattr(srv, "record_miss", full)
    asked = _on_it_call(tmp_path, monkeypatch, "Yes, it's running.", thread="web_diskfull")
    assert asked and [r[1] for r in _thread_rows(tmp_path, "web_diskfull")] == ["After the call: Yes, it's running."]


def test_no_native_test_inherits_the_live_opt_ins():
    import os
    assert not {"ARTURO_NATIVE_AFTER_CALL_ANSWER", "ARTURO_MISS_MAIL_TO"} & set(os.environ)
