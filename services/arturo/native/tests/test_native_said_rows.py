"""RED-first (a real native call, 2027-01-02): the caller asked "What approval am I looking at?", the tool result
went back and Arturo answered in one ~17 s utterance, then the caller hung up ~2 s after it ended. The phone commits an
Arturo row only when a newer row opens or the call stops, and it posts its journal before it stops, so that last reply
never reached the journal: the miss ledger, the gm record and the call summary all said "no answer".

The native server now keeps each Arturo row it sends the phone and writes them to its ledger when an utterance ends
(and at the call's end), so finalize can fold in a reply the phone never committed. A bare hesitation sound is no row;
a private call writes nothing."""
import asyncio
import sqlite3

from services.arturo.native.tool_ledger import ToolLedger
from services.arturo.native.tests.test_native import _audio_frame, _call, _client, _run, _server


def _said(tmp_path):
    con = sqlite3.connect(str(tmp_path / "native" / "tool_ledger.sqlite3"))
    try:
        return [tuple(r) for r in con.execute("SELECT conversation_id, seq, text FROM spoken ORDER BY seq")]
    finally:
        con.close()


def _reply(p, text, pieces=2):
    step = max(1, len(text) // pieces)
    for i in range(0, len(text), step):
        p.push({"type": "session.output_transcript.delta", "delta": text[i:i + step]})
        p.push(_audio_frame())


async def _quiet(p, n=10, wait=0.8):           # SPAN_TAIL_S = 0.8 s of quiet ends an utterance
    for _ in range(n):
        p.push(_audio_frame(rms=0))
    await asyncio.sleep(wait)


def test_each_reply_is_written_when_its_utterance_ends(tmp_path, monkeypatch):
    async def script(ws, p):
        p.push({"type": "session.started"})
        p.push({"type": "session.input_transcript.delta", "delta": "What about now"})
        _reply(p, "Now you're on the Approvals page.")
        await _quiet(p)
        p.push({"type": "session.input_transcript.delta", "delta": "What approval am I looking at?"})
        _reply(p, "It's the card about the corrected Monday invite.", pieces=4)
        await _quiet(p)
        # written at the utterance's end: before the call ends (the phone finalizes before it stops)
        for _ in range(40):
            rows = _said(tmp_path)
            if len(rows) == 2:
                break
            await asyncio.sleep(0.05)
        assert [r[2] for r in rows] == ["Now you're on the Approvals page.",
                                        "It's the card about the corrected Monday invite."], rows

    async def go():
        s = _server(tmp_path, monkeypatch)
        c = await _client(s)
        try:
            await _call(c, script)
        finally:
            await c.close()
        rows = _said(tmp_path)
        assert len({r[0] for r in rows}) == 1 and rows[0][0].startswith("native-")
        assert [r[1] for r in rows] == [0, 1]
    _run(go())


def test_a_reply_cut_off_by_the_hang_up_is_written_at_the_end(tmp_path, monkeypatch):
    async def script(ws, p):
        p.push({"type": "session.started"})
        p.push({"type": "session.input_transcript.delta", "delta": "What approval am I looking at?"})
        _reply(p, "It's the card about the")
        await asyncio.sleep(0.3)                          # the caller hangs up mid-utterance

    async def go():
        s = _server(tmp_path, monkeypatch)
        c = await _client(s)
        try:
            await _call(c, script)
        finally:
            await c.close()
        for _ in range(50):                              # the call's teardown writes it off the loop
            if _said(tmp_path):
                break
            await asyncio.sleep(0.05)
        assert [r[2] for r in _said(tmp_path)] == ["It's the card about the"]
    _run(go())


def test_a_bare_sound_is_no_row(tmp_path, monkeypatch):
    async def script(ws, p):
        p.push({"type": "session.started"})
        p.push({"type": "session.input_transcript.delta", "delta": "it's actually"})
        _reply(p, "Uh-h", pieces=1)
        await _quiet(p)

    async def go():
        s = _server(tmp_path, monkeypatch)
        c = await _client(s)
        try:
            await _call(c, script)
        finally:
            await c.close()
        await asyncio.sleep(0.3)
        assert _said(tmp_path) == []
    _run(go())


def test_a_private_call_writes_nothing(tmp_path, monkeypatch):
    async def script(ws, p):
        p.push({"type": "session.started"})
        p.push({"type": "session.input_transcript.delta", "delta": "What approval am I looking at?"})
        _reply(p, "It's the card about the corrected Monday invite.")
        await _quiet(p)

    async def go():
        s = _server(tmp_path, monkeypatch)
        monkeypatch.setattr(s.tools, "is_private", lambda conv: True, raising=False)
        c = await _client(s)
        try:
            await _call(c, script)
        finally:
            await c.close()
        await asyncio.sleep(0.3)
        assert _said(tmp_path) == []
    _run(go())


def test_the_ledger_keeps_rows_in_order_and_redaction_removes_them(tmp_path):
    led = ToolLedger(tmp_path / "native")
    led.record_spoken("native-a", [{"text": "One.", "ts": 1.0}, {"text": "", "ts": 2.0}, {"text": "Two.", "ts": 3.0}])
    led.record_spoken("native-a", [{"text": "One.", "ts": 1.0}, {"text": "", "ts": 2.0}, {"text": "Two, three.", "ts": 4.0}])
    assert [(r["seq"], r["text"], r["ts"]) for r in led.spoken_for("native-a")] == [(0, "One.", 1.0),
                                                                                    (2, "Two, three.", 4.0)]
    led.redact_conversation("native-a")
    assert led.spoken_for("native-a") == []


class _Ledger:
    def __init__(self):
        self.rows, self.threads, self.forgot = {}, [], 0

    def record_spoken(self, conv, rows, allowed=None):
        import threading
        self.threads.append(threading.current_thread().name)
        if allowed is not None and not allowed():                # the real ledger asks inside its write transaction
            return False
        self.rows[conv] = [r["text"] for r in rows]
        return True

    def forget_spoken(self, conv):
        self.forgot += 1
        self.rows.pop(conv, None)


def test_an_older_snapshot_never_overwrites_a_newer_one():
    from services.arturo.native.server import SaidWriter
    led = _Ledger()
    w = SaidWriter(led, "native-o", lambda: False)
    w.write(2, [{"text": "Two, three."}])
    w.write(1, [{"text": "Two."}])                           # queued earlier, ran later
    assert led.rows["native-o"] == ["Two, three."]


def test_a_call_that_turned_private_while_a_write_ran_keeps_nothing():
    from services.arturo.native.server import SaidWriter
    led = _Ledger()
    answers = iter([False, True])                             # public when the write starts, private inside the write
    w = SaidWriter(led, "native-p", lambda: next(answers, True))
    w.write(1, [{"text": "It's the card."}])
    assert "native-p" not in led.rows and led.forgot == 0       # never written, so nothing to delete after
    w.write(2, [{"text": "More."}])                           # private from the start: not written at all
    assert "native-p" not in led.rows and len(led.threads) == 1


def test_a_write_never_runs_on_the_event_loop_when_the_pool_is_gone():
    import threading
    from services.arturo.native.server import SaidWriter

    class Gone:
        def submit(self, *a, **k):
            raise RuntimeError("cannot schedule new futures after shutdown")
    led = _Ledger()
    t = SaidWriter(led, "native-g", lambda: False).submit(Gone(), 1, [{"text": "Bye."}])
    t.join(5)
    assert led.rows["native-g"] == ["Bye."] and led.threads != [threading.current_thread().name]


def test_forget_spoken_deletes_the_rows(tmp_path):
    led = ToolLedger(tmp_path / "native")
    led.record_spoken("native-f", [{"text": "One.", "ts": 1.0}])
    led.forget_spoken("native-f")
    assert led.spoken_for("native-f") == []


def test_the_privacy_check_runs_inside_the_write_transaction(tmp_path):
    # the redaction finishes between a check before the write and the write itself: the rows must never commit
    led = ToolLedger(tmp_path / "native")
    state = {"private": False, "checks": 0}

    def is_private():
        state["checks"] += 1
        if state["checks"] == 1:                            # a check before the write: public; then it turns private
            state["private"] = True
            led.redact_conversation("native-r")
            return False
        return state["private"]
    led.record_spoken("native-r", [{"text": "It's the card."}], allowed=lambda: not is_private())
    assert led.spoken_for("native-r") == []
    assert led.record_spoken("native-r2", [{"text": "Fine."}], allowed=lambda: True) is True
    assert [r["text"] for r in led.spoken_for("native-r2")] == ["Fine."]


def test_a_thread_that_cannot_start_never_breaks_the_teardown(monkeypatch):
    # close() writes the last rows before it schedules the teardown: a write that cannot start is logged and dropped
    from services.arturo.native import server as srv

    class Gone:
        def submit(self, *a, **k):
            raise RuntimeError("cannot schedule new futures after shutdown")

    class NoThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")
    monkeypatch.setattr(srv.threading, "Thread", NoThread)
    assert srv.SaidWriter(_Ledger(), "native-t", lambda: False).submit(Gone(), 1, [{"text": "Bye."}]) is None
