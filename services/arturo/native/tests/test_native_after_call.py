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
