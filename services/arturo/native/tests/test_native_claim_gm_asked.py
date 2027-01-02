"""RED-first (call native-ad3d59941eb6, 2026-12-02): three long replies ending "... I asked" / "I've asked" (gm) were
withdrawn mid-speech although gm_command had handed the question to gm 4-22 s before each. A handed-over gm_command is
ok:false in the ledger (no answer yet), and only ok:true rows backed a claim, so a true "I asked gm" could never be
backed. A gm_command that reached gm in this turn (or the last minute) backs "I asked / told gm" (a message claim); it
never backs "fixed / saved / done"; one that did not reach gm backs nothing."""
import json
import time

from services.arturo.native import claim_gate
from services.arturo.native import tools as ntools
from services.arturo.native.tests.test_native import _fleet, _tools

HANDED = "gm has it; the answer comes to your chat. Tell the operator that in a few words and move on."
ANSWERED = "gm says: the card is filed."
UNREACHED = "Could not reach gm: the message store is locked."
ASK = {"prompt": "the approval card text input lags on the phone"}


def _gm(tmp_path, reply):
    t, _ = _tools(tmp_path, reply=lambda name, args: reply)
    b = _fleet(t)
    since = time.time() - 1
    t.execute(b, "c1", "gm_command", json.dumps(ASK))
    return t, b, since


def test_a_handed_over_gm_command_backs_i_asked_gm(tmp_path):
    t, b, since = _gm(tmp_path, HANDED)
    assert t.backed(b.conversation_id, since, ("action", "message", "ask")) is True


def test_it_never_backs_done_saved_fixed_or_a_send(tmp_path):
    t, b, since = _gm(tmp_path, HANDED)
    for cls in ("fix", "save", "stop", "message"):
        assert t.backed(b.conversation_id, since, ("action", cls)) is False, cls


def test_a_send_claim_after_a_gm_hand_over_is_still_withdrawn(tmp_path):
    t, b, since = _gm(tmp_path, HANDED)
    for line in ("I've texted you the address.", "I asked gm and sent you the link.", "Sent. Anything else?"):
        gate = claim_gate.ClaimGate(is_backed=lambda k: t.backed(b.conversation_id, since, k))
        gate.feed_transcript(line)
        assert gate.blocked, line


def test_ask_verbs_alone_are_tagged():
    assert claim_gate.tag_ask(claim_gate.claim_kinds("I've asked"), "I've asked") == [("action", "message", "ask")]
    assert claim_gate.tag_ask(claim_gate.claim_kinds("I told gm"), "I told gm") == [("action", "message", "ask")]
    assert claim_gate.tag_ask(claim_gate.claim_kinds("I've sent it"), "I've sent it") == [("action", "message")]


def test_gm_answered_backs_i_asked_too(tmp_path):
    t, b, since = _gm(tmp_path, ANSWERED)
    assert t.backed(b.conversation_id, since, ("action", "message", "ask")) is True


def test_a_gm_command_that_never_reached_gm_backs_nothing(tmp_path):
    t, b, since = _gm(tmp_path, UNREACHED)
    assert t.backed(b.conversation_id, since, ("action", "message", "ask")) is False


def test_only_this_turns_hand_over_backs_it_never_an_earlier_one(tmp_path, monkeypatch):
    t, b, since = _gm(tmp_path, HANDED)
    assert t.backed(b.conversation_id, since, ("action", "message", "ask")) is True
    monkeypatch.setattr(ntools, "RECENT_RECEIPT_S", 0.0)
    later_turn = time.time() + 600                              # a later turn: that hand-over is not this claim's
    assert t.backed(b.conversation_id, later_turn, ("action", "message", "ask")) is False
    assert t.backed("another-call", since, ("action", "message", "ask")) is False


def test_the_12_02_lines_are_no_longer_withdrawn(tmp_path):
    t, b, since = _gm(tmp_path, HANDED)
    for line in ("I've got it clear that when you try to type a custom response in an approval card on your iOS app, "
                 "the text input lags badly. I asked",
                 "And while I was speaking, the response appeared on your screen, then stopped and then disappeared. "
                 "I've asked",
                 "Well, I've asked"):
        gate = claim_gate.ClaimGate(is_backed=lambda k: t.backed(b.conversation_id, since, k))
        for word in line.split(" "):
            gate.feed_transcript(word + " ")
        assert not gate.blocked, line


# ---- a late block keeps what was already heard -------------------------------------------------------------------
def test_kept_text_is_what_came_before_the_claims_sentence():
    gate = claim_gate.ClaimGate(is_backed=lambda k: False)
    assert gate.kept_text("The text input lags badly. I've sent") == "The text input lags badly."
    assert gate.kept_text("I've sent") == ""
    # a claim that needs its closing punctuation never survives: the cut is in the words before the blocking delta
    assert gate.kept_text("Sent") == ""
    assert gate.kept_text("Okay. All done") == "Okay."
    assert gate.kept_text("Got it. The message went through") == "Got it."


def test_spoke_resets_per_utterance():
    gate = claim_gate.ClaimGate(is_backed=lambda k: True)
    gate.feed_transcript("Hello there. ")
    gate.feed_audio(b"\x01\x00" * 160, 0.0)       # speech: all-zero PCM is the silence between utterances (#1104)
    assert gate.release(1.0) and gate.spoke
    gate.end_utterance(2.0)
    assert not gate.spoke
    gate.feed_audio(b"\x01\x00" * 160, 3.0)
    gate.release(3.5)
    gate.barge()
    assert not gate.spoke


def test_a_block_after_spoken_words_keeps_them_on_the_phone(tmp_path, monkeypatch):
    import asyncio
    from services.arturo.native.tests.test_native import _audio_frame, _call, _client, _run, _server

    async def script(ws, p):
        p.push({"type": "session.started"})
        p.push({"type": "session.input_transcript.delta", "delta": "the approval text box lags"})
        p.push({"type": "session.output_transcript.delta", "delta": "Got it, the text box lags while you type. "})
        for _ in range(4):
            p.push(_audio_frame())
        await asyncio.sleep(0.8)                                  # past the hold: those words were heard
        p.push({"type": "session.output_transcript.delta", "delta": "I've sent it to them."})
        for _ in range(10):
            p.push(_audio_frame(rms=0))
        await asyncio.sleep(1.0)

    async def go():
        s = _server(tmp_path, monkeypatch)
        c = await _client(s)
        try:
            got, p = await _call(c, script)
        finally:
            await c.close()
        rows = [m for m in got if isinstance(m, dict) and m.get("type") == "transcript" and m["who"] == "arturo"]
        assert not any(m.get("withdrawn") for m in rows), rows
        assert rows[-1]["text"] == "Got it, the text box lags while you type.", rows
        assert not any("sent it" in m["text"] for m in rows)
        corr = [f for f in p.sent if f["type"] == "session.commentary.append"]
        assert corr and corr[0]["content"] == claim_gate.CORRECTION
    _run(go())


def test_the_miss_row_counts_the_blocks():
    from services.arturo.native.server import miss_row
    row = miss_row("c1", "", "Sure.", ["gm_command"], [], 3, now=1, claims_late_kept=2)
    assert row["claims_withdrawn"] == 3 and row["claims_late_kept"] == 2
    assert "3 replies withdrawn by the claim gate (2 after part was spoken" in row["why"]
