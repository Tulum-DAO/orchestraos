"""RED-first (call native-82e91c77aa11, 2026-12-08, 8 s): the caller paused mid-sentence, GPT-Live started a reply 0.05 s
later, the caller went on ("it can") and the reply was dropped, twice. The call journal kept two Arturo turns, "Uh-h" and
"uh.", and the miss ledger counted "uh" as words said after the ask. A row that is only a hesitation sound is no reply:
it is held back until real words follow, and never reaches the phone (caption, journal) if none do."""
import asyncio

from services.arturo.native import server as srv
from services.arturo.native.tests.test_native import _audio_frame, _call, _client, _run, _server


def test_bare_sounds():
    for text in ("Uh-h", "uh.", "Um", "uh-huh", "Mm-hm.", "mhm", "Hmm...", "Er, uh", "Oh.", "ah"):
        assert srv.bare_sound(text), text
    for text in ("", "Uh, the fleet is fine.", "Huh? Say that again.", "Okay.", "Mm, no.", "The build is green.",
                 "Um, 42.", "Uh, 你好。", "Ah, sí."):
        assert not srv.bare_sound(text), text


def test_a_bare_sound_answers_nothing():
    for said in ("Uh-h", "uh.", "Uh-h uh.", "Um. Let me check."):
        assert srv.only_fillers(said), said
    for said in ("Uh, the fleet is fine.", "Um, 42.", "Uh, 你好。"):
        assert not srv.only_fillers(said), said


def _rows(got):
    return [m for m in got if isinstance(m, dict) and m.get("type") == "transcript" and m["who"] == "arturo"]


def test_the_12_08_call_leaves_no_arturo_row(tmp_path, monkeypatch):
    async def script(ws, p):
        p.push({"type": "session.started"})
        p.push({"type": "session.input_transcript.delta", "delta": "it's actually gonna use chatgpt live 1.1.0 duplex "
                                                                    "conversational like"})
        p.push({"type": "session.output_transcript.delta", "delta": "Uh"})
        p.push(_audio_frame())
        p.push({"type": "session.output_transcript.delta", "delta": "-h"})
        p.push(_audio_frame())
        for _ in range(6):
            p.push(_audio_frame(rms=0))
        await asyncio.sleep(0.8)
        p.push({"type": "session.input_transcript.delta", "delta": "it can"})
        p.push({"type": "session.output_transcript.delta", "delta": "uh."})
        p.push(_audio_frame())
        for _ in range(6):
            p.push(_audio_frame(rms=0))
        await asyncio.sleep(0.8)

    async def go():
        s = _server(tmp_path, monkeypatch)
        c = await _client(s)
        try:
            got, _ = await _call(c, script)
        finally:
            await c.close()
        assert _rows(got) == [], _rows(got)
        users = [m["text"] for m in got if isinstance(m, dict) and m.get("type") == "transcript" and m["who"] == "user"]
        assert users and users[-1] == "it can"                    # the caller's own rows are untouched
    _run(go())


def test_a_sound_then_words_is_one_new_row(tmp_path, monkeypatch):
    async def script(ws, p):
        p.push({"type": "session.started"})
        p.push({"type": "session.input_transcript.delta", "delta": "how is the fleet"})
        p.push({"type": "session.output_transcript.delta", "delta": "Uh, "})
        p.push(_audio_frame())
        p.push({"type": "session.output_transcript.delta", "delta": "the fleet is fine."})
        p.push(_audio_frame())
        for _ in range(6):
            p.push(_audio_frame(rms=0))
        await asyncio.sleep(0.8)

    async def go():
        s = _server(tmp_path, monkeypatch)
        c = await _client(s)
        try:
            got, _ = await _call(c, script)
        finally:
            await c.close()
        rows = _rows(got)
        assert rows and rows[0]["new"] is True and rows[-1]["text"] == "Uh, the fleet is fine.", rows
        assert all("Uh" != m["text"].strip(" ,") for m in rows), rows
    _run(go())
