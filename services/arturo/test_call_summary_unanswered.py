"""RED-first (call native-6e84552fb1b8, 2027-01-02): the call's journal ended on the caller's ask ("What approval am I
looking at?") and its tool run, with no reply after it. The summary's headline still showed the last reply ("Now you're
on the Approvals page"), and the gm record paired the ask with it. A reply is never attributed to an ask it did not
follow: an ask with no reply after it is marked unanswered, and the gm digest is written from the answered part only.
A closing word ("thanks", "bye") is no ask."""
import pytest

from services.arturo import endcall
from services.arturo import finalize_merge as fm
from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared fixture

ASK = "What approval am I looking at?"
CALL = [{"role": "user", "text": "What am I looking at right now", "ts": 1},
        {"role": "arturo", "text": "You're on gm's details.", "ts": 2},
        {"role": "user", "text": "What about now", "ts": 3},
        {"role": "arturo", "text": "Now you're on the Approvals page.", "ts": 4},
        {"role": "user", "text": ASK, "ts": 5},
        {"role": "tool", "tool": "read_screen_context", "ts": 5.1},
        {"role": "surface", "ts": 5.2}]


def test_the_trailing_ask_is_the_unanswered_one():
    answered, ask = endcall.unanswered_tail(CALL)
    assert ask == ASK and answered == CALL[:4]
    assert endcall.unanswered_tail(CALL + [{"role": "arturo", "text": "The Monday invite card.", "ts": 9}])[1] is None
    assert endcall.unanswered_tail(CALL[:4] + [{"role": "user", "text": "thanks", "ts": 9}])[1] is None
    assert endcall.unanswered_tail(CALL[:4] + [{"role": "user", "text": "Okay, bye!", "ts": 9}])[1] is None
    assert endcall.unanswered_tail(CALL + [{"role": "arturo", "text": "uh.", "ts": 9}])[1] == ASK   # a sound is no reply


def test_the_headline_marks_it_unanswered_instead_of_pairing_the_last_reply():
    s = fm.summarize(CALL)
    assert s.splitlines()[1] == f"Unanswered: {ASK}" and "Approvals page" not in s
    answered = CALL + [{"role": "arturo", "text": "The Monday invite card.", "ts": 9}]
    assert fm.summarize(answered).splitlines()[1] == "The Monday invite card."


def test_the_full_transcript_says_no_reply_came():
    t = endcall.build_full_transcript(CALL)
    assert t.splitlines()[-1] == "(no reply to the operator's last words before the call ended)"
    assert "no reply" not in endcall.build_full_transcript(CALL[:4])


def test_the_gm_digest_is_written_without_the_unanswered_ask(P, monkeypatch):
    seen = []

    def complete(messages=None, **k):
        seen.append(messages[-1]["content"])
        return P._brain.make_response("FYI, handled by Arturo: Ada asked what about now. "
                                      "Arturo said the Approvals page.", None, "stop")
    monkeypatch.setenv("ARTURO_GM_DIGEST", "1")
    monkeypatch.setattr(P, "_owner_label", lambda: "Ada")
    monkeypatch.setattr(P, "brain", type("B", (), {"complete": staticmethod(complete)}))
    summary, transcript = P._gm_call_note(CALL, fm.summarize(CALL))
    assert ASK not in seen[0] and "Approvals page" in seen[0]
    assert summary.endswith(f"Unanswered: {ASK!r}") and transcript is None


@pytest.mark.parametrize("env", [{"ARTURO_GM_DIGEST": "0"}, {"ARTURO_GM_INJECT_FULL": "1"}])
def test_the_other_gm_notes_mark_it_too(P, monkeypatch, env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    summary, transcript = P._gm_call_note(CALL, fm.summarize(CALL))
    assert f"Unanswered: {ASK}" in summary + (transcript or "") or "no reply" in (transcript or "")
    assert "Approvals page" not in summary.splitlines()[-1]
