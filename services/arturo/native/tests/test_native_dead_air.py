"""RED-first (call native-bfc662708a87, 2026-12-04): both tools were done at 16:35:55, a late result went in as a note
nothing made GPT-Live voice, and Arturo said nothing for 65 s. DEAD_AIR_S of silence while the caller's ask has only
fillers after it (or a delegation / handed-over tool is still out) -> ONE thinking note naming the ask; it counts as
activity for the idle hang-up; nothing when Arturo already answered; a new silent stretch can nudge again."""
import types

from services.arturo.native import server as srv

ASK = "They added us to their ad account but I'm not seeing it"


class _Driver:
    def __init__(self):
        self.sent = []

    def send(self, frame):
        self.sent.append(frame)


class _Spend:
    def __init__(self):
        self.activity_calls = 0

    def activity(self):
        self.activity_calls += 1


def _call(said="Let me check.", busy=False, running=False, speaking=False, user_speaking=False):
    session = types.SimpleNamespace(
        started=True, assistant_speaking=speaking, user_speaking=user_speaking, clock=lambda: 1000.0,
        _busy=lambda before: ["d1"] if busy else [],
        orchestra=types.SimpleNamespace(accepted_running=lambda names=None: running))
    return types.SimpleNamespace(
        mode="live", driver=_Driver(), t0=0.0, session=session, _out_speech_t=10.0, _out_play_end=0.0, _voiced_end=8.0,
        last_ask=ASK, said_after_ask=said, spend=_Spend(), dead_air=[], _dead_air_from=None,
        binding=types.SimpleNamespace(conversation_id="native-test"))


def _check(c, now):
    srv.NativeCall._check_dead_air(c, now)
    return [f for f in c.driver.sent if f["type"] == "session.thinking.append"]


def test_the_12_04_shape_gets_one_nudge_naming_the_ask():
    c = _call()
    assert _check(c, 10.0 + srv.DEAD_AIR_S - 1) == []                   # not yet
    notes = _check(c, 10.0 + srv.DEAD_AIR_S + 0.5)
    assert len(notes) == 1 and ASK in notes[0]["content"] and "what you are still waiting on" in notes[0]["content"]
    assert c.spend.activity_calls == 1 and c.dead_air[0]["what"] == ["unanswered ask"]
    assert len(_check(c, 10.0 + srv.DEAD_AIR_S + 30)) == 1              # once per silent stretch


def test_a_new_silent_stretch_can_nudge_again():
    c = _call()
    _check(c, 10.0 + srv.DEAD_AIR_S + 1)
    c._out_speech_t = 60.0                                               # Arturo spoke, then went quiet again
    assert len(_check(c, 60.0 + srv.DEAD_AIR_S + 1)) == 2


def test_an_answered_ask_with_nothing_out_is_left_alone():
    c = _call(said="The invite went to the other business email; check Business settings, Requests.")
    assert _check(c, 10.0 + srv.DEAD_AIR_S + 5) == []


def test_work_still_out_nudges_even_after_an_answer():
    for kw, what in (({"busy": True}, "delegation out"), ({"running": True}, "tool running")):
        c = _call(said="Here's what I have so far.", **kw)
        notes = _check(c, 10.0 + srv.DEAD_AIR_S + 1)
        assert len(notes) == 1 and c.dead_air[0]["what"] == [what], kw


def test_nobody_is_interrupted():
    for kw in ({"speaking": True}, {"user_speaking": True}):
        assert _check(_call(**kw), 10.0 + srv.DEAD_AIR_S + 5) == [], kw


def test_the_caller_speaking_restarts_the_clock():
    c = _call()
    c._voiced_end = 25.0
    assert _check(c, 25.0 + srv.DEAD_AIR_S - 1) == []


def test_the_miss_row_counts_the_nudges():
    row = srv.miss_row("c1", "", "Sure.", [], [], 0, now=1, dead_air=2)
    assert row["dead_air"] == 2 and "went silent" in row["why"] and "2 times" in row["why"]
    assert srv.miss_row("c1", "", "Sure.", [], [], 0, now=1) is None


def test_at_most_three_nudges_and_three_idle_extensions_per_call():
    c = _call()
    t = 10.0
    for _ in range(5):                                                   # five silent stretches
        _check(c, t + srv.DEAD_AIR_S + 1)
        t += 100.0
        c._out_speech_t = t
    assert len([f for f in c.driver.sent if f["type"] == "session.thinking.append"]) == srv.DEAD_AIR_MAX == 3
    assert c.spend.activity_calls == 3


def test_silence_counts_from_the_end_of_the_audio_still_playing():
    c = _call()
    c._out_play_end = 40.0                                               # paced backlog plays until 40 s
    assert _check(c, 10.0 + srv.DEAD_AIR_S + 1) == []
    assert _check(c, 40.0 + srv.DEAD_AIR_S - 1) == []
    assert len(_check(c, 40.0 + srv.DEAD_AIR_S + 1)) == 1


def test_a_speech_frame_sets_its_play_end_behind_the_backlog():
    import numpy as np
    pacer = srv.DownlinkPacer("c")
    pacer.queued_s = 3.0                                                 # 3 s already waiting for the phone
    out = []
    fake = types.SimpleNamespace(downlink=pacer, _turn_open=None, _turn_frame=None, _out_play_end=0.0,
                                 out=types.SimpleNamespace(put_nowait=out.append))
    pcm = (np.sin(np.arange(3200) / 5.0) * 8000).astype("<i2").tobytes()          # 0.1 s of speech
    t0 = srv.time.monotonic()
    srv.NativeCall.emit(fake, pcm)
    assert fake._out_play_end >= t0 + 3.0 + 0.1 - 0.01 and out == [pcm]
    after_speech = fake._out_play_end
    srv.NativeCall.emit(fake, b"\0" * 3200)                              # digital silence never moves it
    assert fake._out_play_end == after_speech


def test_the_log_line_names_the_call_the_wait_the_ask_and_the_count(caplog):
    import logging
    c = _call()
    with caplog.at_level(logging.WARNING):
        _check(c, 10.0 + srv.DEAD_AIR_S + 2)
    line = [r.getMessage() for r in caplog.records if "DEAD-AIR" in r.getMessage()][0]
    assert "native-test" in line and "nudge_n=1" in line and "waited_s=22.0" in line and "ad account" in line


def test_the_nudge_is_a_thinking_note_only():
    c = _call()
    _check(c, 10.0 + srv.DEAD_AIR_S + 1)
    assert [f["type"] for f in c.driver.sent] == ["session.thinking.append"]


def test_a_live_call_gets_the_nudge_from_the_tick(tmp_path, monkeypatch):
    import asyncio
    from services.arturo.native.tests.test_native import _audio_frame, _call as _live_call, _client, _run, _server
    monkeypatch.setattr(srv, "DEAD_AIR_S", 1.0)

    async def script(ws, p):
        p.push({"type": "session.started"})
        p.push({"type": "session.input_transcript.delta", "delta": ASK})
        p.push({"type": "session.output_transcript.delta", "delta": "Let me check."})
        for _ in range(3):
            p.push(_audio_frame())
        for _ in range(10):
            p.push(_audio_frame(rms=0))
        await asyncio.sleep(3.5)

    async def go():
        s = _server(tmp_path, monkeypatch)
        c = await _client(s)
        try:
            got, p = await _live_call(c, script)
        finally:
            await c.close()
        notes = [f for f in p.sent if f["type"] == "session.thinking.append" and "said nothing" in f["content"]]
        assert len(notes) == 1 and ASK in notes[0]["content"], [f["type"] for f in p.sent]
    _run(go())


# ---- review round 1 -------------------------------------------------------------------------------------------
def test_a_dropped_provider_socket_ends_the_call_and_never_kills_the_tick():
    import asyncio
    from services.arturo.native.session import TransportDown
    closed = []

    class _Down:
        disconnected = False

        def send(self, frame):
            raise TransportDown("closed")

    async def go():
        c = _call()
        c.driver = _Down()

        async def close(reason):
            closed.append(reason)
        c.close = close
        srv.NativeCall._check_dead_air(c, 10.0 + srv.DEAD_AIR_S + 1)    # must not raise
        await asyncio.sleep(0)
        return c
    c = asyncio.run(go())
    assert closed == ["connection lost"] and c.dead_air == []


def test_a_known_disconnect_sends_nothing():
    c = _call()
    c.driver.disconnected = True
    assert _check(c, 10.0 + srv.DEAD_AIR_S + 5) == []


def test_a_pause_the_caller_asked_for_is_not_dead_air():
    for ask in ("hold on, let me find it", "Okay, thanks.", "give me a minute", "That's all, bye"):
        c = _call(said="Sure.")
        c.last_ask = ask
        assert _check(c, 10.0 + srv.DEAD_AIR_S + 5) == [], ask
    c = _call(said="Sure.", busy=True)                                   # work still out: still nudged
    c.last_ask = "hold on"
    assert len(_check(c, 10.0 + srv.DEAD_AIR_S + 5)) == 1


def test_a_quiet_callers_transcript_restarts_the_clock():
    c = _call()
    c.session._last_user_t = 25.0                                        # words heard, voice too soft for _voiced_end
    assert _check(c, 25.0 + srv.DEAD_AIR_S - 1) == []
