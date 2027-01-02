"""gm's late answer goes into a live call as a note that tells Arturo to say it now, unprompted (Shaw 2027-01-02: "the
moment the answer to its request arrives, Arturo must know it arrived and tell the user, unprompted").

A side-port GPT-Live probe (native-680395ab66f0, 2027-01-02) had gm's tokened answer matched and queued 1.7 s after it
landed, and the provider accepted the append, but nothing was said: the note was a bare "gm (typed, during this call):
..." chat line with no instruction, while every other late tool result says "tell the operator it came back".
"""
from services.arturo.native import protocol
from services.arturo.native.server import NativeCall

ANSWER = "pm-example: not registered, no session."


def test_gms_late_answer_tells_arturo_to_say_it_now_as_news():
    notes = NativeCall._late_notes("gm_command", True, ANSWER)
    assert ANSWER in notes[0]
    head = notes[0].split(ANSWER)[0].lower()
    assert "gm" in head and "tell the operator" in head and "now" in head and "unprompted" in head


def test_a_long_gm_answer_is_split_into_appends_that_each_fit():
    notes = NativeCall._late_notes("gm_command", True, "word " * 3000)
    assert len(notes) > 1
    assert all(len(n) <= protocol.APPEND_MAX_TOKENS * 4 for n in notes)


def test_secret_shapes_in_gms_answer_are_blanked():
    notes = NativeCall._late_notes("gm_command", True, "the key is sk-ant-api03-" + "a" * 40)
    assert "sk-ant-api03-aaaa" not in " ".join(notes)
