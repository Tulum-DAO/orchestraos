"""The downlink pacer drains on GPT-Live's digital silence, so a backlog never becomes permanent delay.

GPT-Live streams one continuous 1x stream: between replies it sends all-zero frames. The pacer sends at 1x and never
catches up, so before this every burst it queued stayed queued for the rest of the call: a call on 2026-12-15 ended
with 16.7 s of Arturo's audio still waiting on the server (four replies never reached the phone). While the pacer holds
more than DOWNLINK_DRAIN_ABOVE_S, an ALL-ZERO frame is dropped at enqueue instead of queued. A frame with any non-zero
sample is never dropped: Arturo is never cut while GPT-Live is talking, only the silence between his replies shrinks.
"""
import asyncio
import logging
import time
from pathlib import Path

import pytest

from services.arturo import openai_live
from services.arturo.native import server as srv
from services.arturo.native.tests.test_native import _pcm, _run, _server

ZERO = bytes(3200)                       # 100 ms of GPT-Live's digital silence


def _quiet(seed=0):
    """100 ms that is all but silent: one sample of 1. Still audio GPT-Live sent, never 'silence' to the drain."""
    b = bytearray(3200)
    b[2 * (seed % 1600)] = 1
    return bytes(b)


def _call(tmp_path, monkeypatch):
    class Sock:
        def __init__(self):
            self.sent = []

        async def send_bytes(self, b):
            self.sent.append(("audio", time.monotonic(), bytes(b)))

        async def send_str(self, s):
            self.sent.append(("text", time.monotonic(), s))

    s = _server(tmp_path, monkeypatch)
    sock = Sock()
    return srv.NativeCall(s, sock, "fleet", "iphone"), sock


def _queued(call):
    return [m for m in call.out._queue]


def test_zero_frames_behind_a_backlog_are_drained_and_counted(tmp_path, monkeypatch):
    async def go():
        call, _ = _call(tmp_path, monkeypatch)
        for i in range(30):
            call.emit(_pcm(0.1, seed=i))                 # a 3 s reply GPT-Live sent faster than real time
        for _ in range(20):
            call.emit(ZERO)                              # then 2 s of the silence between replies
        call.emit(_pcm(0.1, seed=99))                    # the next reply
        return call, _queued(call)

    call, q = _run(go())
    audio = [m for m in q if isinstance(m, (bytes, bytearray))]
    assert ZERO not in audio, "silence queued behind a 3 s backlog"
    assert len(audio) == 31 and audio[-1] == _pcm(0.1, seed=99)
    assert call.downlink.report()["drained_silence_s"] == 2.0


def test_zero_frames_are_kept_when_nothing_is_backlogged(tmp_path, monkeypatch):
    """A pause is only shortened while the pacer is behind: on time, the phone gets every frame."""
    async def go():
        call, _ = _call(tmp_path, monkeypatch)
        for _ in range(3):
            call.emit(ZERO)                              # 0.3 s queued: under the drain line
        return call, _queued(call)

    call, q = _run(go())
    assert q == [ZERO] * 3
    assert call.downlink.report()["drained_silence_s"] == 0.0


def test_a_replys_own_speech_and_its_quiet_frames_are_never_dropped(tmp_path, monkeypatch):
    """The live rule: never cut Arturo while GPT-Live keeps talking. Inner and trailing frames that carry any sample,
    however quiet, all reach the phone, backlog or not."""
    reply = [_pcm(0.1, seed=i) for i in range(30)] + [_quiet(i) for i in range(5)] \
        + [_pcm(0.1, seed=50 + i) for i in range(5)] + [_quiet(i + 9) for i in range(5)]

    async def go():
        call, _ = _call(tmp_path, monkeypatch)
        for f in reply:
            call.emit(f)
        return call, _queued(call)

    call, q = _run(go())
    assert [m for m in q if isinstance(m, (bytes, bytearray))] == reply
    assert call.downlink.report()["drained_silence_s"] == 0.0


def test_control_frames_keep_their_place_across_a_drain(tmp_path, monkeypatch):
    async def go():
        call, _ = _call(tmp_path, monkeypatch)
        for i in range(10):
            call.emit(_pcm(0.1, seed=i))
        call.emit({"type": "audio_end"})
        for _ in range(10):
            call.emit(ZERO)
        call.emit(_pcm(0.1, seed=42))
        return _queued(call)

    q = _run(go())
    kinds = ["end" if isinstance(m, dict) else ("zero" if m == ZERO else "speech") for m in q]
    assert kinds == ["speech"] * 10 + ["end", "speech"], kinds


def test_one_drain_line_per_stretch(tmp_path, monkeypatch, caplog):
    async def go():
        call, _ = _call(tmp_path, monkeypatch)
        for i in range(10):
            call.emit(_pcm(0.1, seed=i))
        for _ in range(10):
            call.emit(ZERO)                              # stretch 1: 1.0 s
        call.emit(_pcm(0.1, seed=11))
        for _ in range(5):
            call.emit(ZERO)                              # stretch 2: 0.5 s
        call.emit(_pcm(0.1, seed=12))

    with caplog.at_level(logging.INFO, logger="arturo-native"):
        _run(go())
    lines = [r.getMessage() for r in caplog.records if "DOWNLINK-DRAIN" in r.getMessage()]
    assert len(lines) == 2, lines
    assert "dropped 1.0 s" in lines[0] and "dropped 0.5 s" in lines[1], lines


def test_a_reply_after_a_pause_goes_out_at_once_not_behind_the_old_burst(tmp_path, monkeypatch):
    """End to end through the real sender: a 2 s burst, 2.5 s of silence at 1x, then the next reply's first frame.
    Without the drain it waits behind the burst for ~2 s; with it, only the drain line's 0.5 s stays ahead of it."""
    async def go():
        call, sock = _call(tmp_path, monkeypatch)
        sender = asyncio.create_task(call._sender())
        for i in range(20):
            call.emit(_pcm(0.1, seed=i))
        for _ in range(25):
            await asyncio.sleep(0.1)
            call.emit(ZERO)
        speech = _pcm(0.1, seed=77)
        emitted = time.monotonic()
        call.emit(speech)
        await asyncio.sleep(0.8)
        call.out.put_nowait(None)
        await asyncio.wait_for(sender, 5)
        sent = next((t for k, t, m in sock.sent if k == "audio" and m == speech), None)
        return emitted, sent

    emitted, sent = _run(go())
    # at most the drain line (kept queued) plus a frame and scheduler slack; ~2 s before the drain
    bound = srv.DOWNLINK_DRAIN_ABOVE_S + 0.25
    assert sent is not None and sent - emitted <= bound, f"the next reply waited {None if sent is None else sent - emitted}"


def test_a_call_shaped_like_the_bad_one_ends_with_no_backlog(tmp_path, monkeypatch):
    """Replay shape of the 2026-12-15 call on a fake clock: a continuous 1x stream of silence with replies that arrive
    faster than real time. The sender drains at exactly 1x. Before the drain each burst stayed queued for good."""
    class Clock:
        now = 0.0

        async def sleep(self, s):
            self.now += s

    clock = Clock()

    async def go():
        call, _ = _call(tmp_path, monkeypatch)
        call.downlink = srv.DownlinkPacer("t", clock=lambda: clock.now, sleeper=clock.sleep)
        sent = 0.0
        for step in range(600):                          # 60 s of provider frames, one per 100 ms
            if step % 100 == 20:
                for i in range(30):
                    call.emit(_pcm(0.1, seed=i))         # a 3 s reply in one burst, every 10 s
            else:
                call.emit(ZERO)
            while not call.out.empty():                  # the sender: 1x, never catching up
                m = call.out.get_nowait()
                if isinstance(m, (bytes, bytearray)):
                    if clock.now >= (step + 1) * 0.1:
                        call.out._queue.appendleft(m)
                        break
                    await call.downlink.await_turn(m)
                    sent += len(m) / 32000.0
            clock.now = max(clock.now, (step + 1) * 0.1)
        return call.downlink.report()

    rep = _run(go())
    assert rep["queued_audio_s"] <= srv.DOWNLINK_DRAIN_ABOVE_S + 0.1, rep
    assert rep["drained_silence_s"] > 0, rep
    assert openai_live.is_speech(_pcm(0.1))


def test_a_stretch_still_open_at_the_end_is_logged_by_the_report(tmp_path, monkeypatch, caplog):
    """The call ends inside a drain stretch (no audio enqueued after it): the report closes it with its line."""
    async def go():
        call, _ = _call(tmp_path, monkeypatch)
        for i in range(10):
            call.emit(_pcm(0.1, seed=i))
        call.emit(ZERO)
        return call.downlink.report()

    with caplog.at_level(logging.INFO, logger="arturo-native"):
        rep = _run(go())
    lines = [r.getMessage() for r in caplog.records if "DOWNLINK-DRAIN" in r.getMessage()]
    assert rep["drained_silence_s"] == 0.1 and len(lines) == 1 and "dropped 0.1 s" in lines[0], lines


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "NaN"])
def test_a_non_finite_drain_line_falls_back_to_the_default(raw):
    """A nan drain line made every comparison false, so EVERY zero frame was dropped even with an empty queue (final
    review of the drain). A non-finite setting now loads as the default; a finite one is kept."""
    import os
    import subprocess
    import sys
    code = "from services.arturo.native import server; print(server.DOWNLINK_DRAIN_ABOVE_S)"
    root = str(Path(srv.__file__).resolve().parents[3])
    for value, want in ((raw, "0.5"), ("0.7", "0.7")):
        env = {**os.environ, "ARTURO_NATIVE_DOWNLINK_DRAIN_ABOVE_S": value}
        out = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr[-500:]
        assert out.stdout.strip().splitlines()[-1] == want, (value, out.stdout)
