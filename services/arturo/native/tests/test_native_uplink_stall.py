"""A call where the phone stops sending audio mid-call (native-e5ef3ca86bf4, 12-10 00:44Z): 7.2 s of uplink, all of it
speech, cut off mid-word, then nothing while the call stayed open. GPT-Live ends a caller's turn only on the silence it
hears (no commit event), so it never answered and the caller hung up after ~14 s of silence. The server now fills a
stalled uplink with silence, so the turn can end and Arturo answers what he heard, and it logs UPLINK-STALL."""
import asyncio
import json

from services.arturo.native import server as srv
from services.arturo.native.tests.test_native import FakeProvider, _client, _fence, _pcm, _run  # noqa: F401
from services.arturo.native.tests.test_native_uplink import CountingProvider, _hang_up, _open, _report, _server


def _silent_appends(p):
    import base64
    n = 0.0
    for f in p.sent:
        if f["type"] == "session.input_audio.append":
            raw = base64.b64decode(f["audio"])
            if raw and not any(raw):
                n += len(raw) / 32000.0
    return n


def _call(tmp_path, monkeypatch, plan):
    """plan: list of ("talk", s) | ("quiet", s) — talk sends speech frames every 100 ms; quiet sends nothing."""
    monkeypatch.setattr(srv, "UPLINK_STALL_S", 0.5)      # the live value; the client sends every 0.1 s

    async def go():
        c = await _client(_server(tmp_path, monkeypatch, CountingProvider))
        try:
            ws, got, rt = await _open(c)
            await ws.send_str(json.dumps({"type": "start"}))
            for _ in range(100):
                if FakeProvider.instances:
                    break
                await asyncio.sleep(0.02)
            p = FakeProvider.instances[0]
            p.push({"type": "session.started"})
            marks = []
            for kind, secs in plan:
                for _ in range(int(round(secs * 10))):
                    if kind == "talk":
                        await ws.send_bytes(_pcm(0.1))
                    await asyncio.sleep(0.1)
                marks.append(_silent_appends(p))
            await _hang_up(ws, rt)
            return p, marks
        finally:
            await c.close()
    return _run(go())


def test_a_phone_that_stops_sending_mid_call_gets_its_silence_filled(tmp_path, monkeypatch):
    p, marks = _call(tmp_path, monkeypatch, [("talk", 0.5), ("quiet", 2.0)])
    assert marks[0] == 0.0                                    # while the phone talks, nothing is added
    assert marks[1] >= 1.2, marks                             # the gap after it reaches the provider as silence
    up = _report(tmp_path)["uplink"]
    assert up["stalls"] == 1 and up["padded_s"] >= 1.2


def test_the_padding_stops_when_the_phone_comes_back(tmp_path, monkeypatch):
    p, marks = _call(tmp_path, monkeypatch, [("talk", 0.5), ("quiet", 1.5), ("talk", 1.0)])
    assert marks[1] > 0.0
    assert marks[2] - marks[1] <= 0.2, marks                  # real audio again: no silence on top of it
    assert _report(tmp_path)["uplink"]["stalls"] == 1


def test_a_phone_that_streams_its_silence_is_never_padded(tmp_path, monkeypatch):
    p, marks = _call(tmp_path, monkeypatch, [("talk", 2.0)])
    assert marks == [0.0]
    up = _report(tmp_path)["uplink"]
    assert up["stalls"] == 0 and up["padded_s"] == 0.0
