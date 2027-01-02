"""CLAIM-GATE-LATE counted digital silence (gm GO msg_3d91b651, measurement msg_421d30ab).

GPT-Live streams all-zero audio between utterances and the server feeds every frame to the gate. release() marked an
utterance "played without words" (and "spoke") when only that silence had passed the 0.3 s hold, so nearly every
reply was counted late (native-769adde9596d: 35 late / 35 replies) although its transcript arrived ~0.2 s AHEAD of its
speech (opening legs over 21 calls: 0.05-0.41 s ahead, never behind). Silence is not speech: only a non-zero frame can
make an utterance late or spoken. A real late transcript (speech before words) is still counted; the hold is unchanged.
"""
from services.arturo.native import claim_gate
from services.arturo.native.tests.test_native import _gate, _pcm

SILENCE = b"\x00" * 3200                               # 0.1 s of 16 kHz PCM16 digital silence


def _silence_between_utterances(g, t0=0.0, frames=5):
    t = t0
    for _ in range(frames):
        g.feed_audio(SILENCE, t)
        t += 0.1
        g.release(t)
    return t


def test_silence_then_words_ahead_of_speech_is_not_late():
    g = _gate(backed=True)
    t = _silence_between_utterances(g)
    g.feed_transcript("Sure, ")                          # the words come 0.2 s before their speech
    t += 0.2
    speech = _pcm()
    g.feed_audio(speech, t)
    assert speech in g.release(t + claim_gate.HOLD_S + 0.01)
    assert g.late == 0


def test_speech_before_its_words_is_still_late_after_silence():
    g = _gate(backed=True)
    t = _silence_between_utterances(g)
    speech = _pcm()
    g.feed_audio(speech, t)
    assert speech in g.release(t + claim_gate.HOLD_S + 0.01)
    g.feed_transcript("Sure, here it is.")
    assert g.late == 1


def test_released_silence_is_not_speech_already_heard():
    # kept_text only applies when some of the utterance's SPEECH played: silence alone must not let a block "keep" a
    # sentence whose audio never reached the caller (server.py: kept = gate.kept_text(prior) if gate.spoke else "")
    g = _gate(backed=False)
    _silence_between_utterances(g)
    assert g.spoke is False
    g.feed_transcript("I checked the list. ")
    g.feed_transcript("I've sent it to gm.")
    assert g.blocked and g.spoke is False


def test_played_speech_still_counts_as_spoken():
    g = _gate(backed=False)
    g.feed_transcript("I checked the list. ")
    g.feed_audio(_pcm(), 0.0)
    assert len(g.release(claim_gate.HOLD_S + 0.01)) == 1 and g.spoke is True
    g.feed_transcript("I've sent it to gm.")
    assert g.blocked and g.kept_text("I checked the list. ") == "I checked the list."


def test_speech_and_silence_released_in_one_batch_still_count_as_speech():
    # test review msg_e744a248: a first- or last-frame-only check would miss these mixed batches
    for frames in ((_pcm(), SILENCE), (SILENCE, _pcm())):
        g = _gate(backed=False)
        for i, f in enumerate(frames):
            g.feed_audio(f, i * 0.05)
        assert len(g.release(claim_gate.HOLD_S + 0.1)) == 2 and g.spoke is True
        w = _gate(backed=True)                           # no words yet: the utterance is late
        for i, f in enumerate(frames):
            w.feed_audio(f, i * 0.05)
        w.release(claim_gate.HOLD_S + 0.1)
        w.feed_transcript("Sure")
        assert w.late == 1
