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
