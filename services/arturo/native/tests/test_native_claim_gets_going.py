""""While that gets going" is a progress claim (call native-555b6f6a0225, 2027-01-02): Arturo said it after a read-back
when nothing had been started, and the gate let it through.

INVARIANT vs main: this only ADDS a progress recogniser. Every utterance main blocks stays blocked (with or without the
new phrase beside it); an utterance main lets through is newly blocked only when it says the thing is going and nothing
running, started, or about to run from a spoken read-back backs it.
"""
import json

import pytest

from services.arturo.native import claim_gate, server as srv
from services.arturo.native.tests.test_native import _fence, _server  # noqa: F401
from services.arturo.native.tests.test_native_receipt_phrasing import MAIN_COMPLETIONS

PROGRESS = ("state", "progress")


@pytest.mark.parametrize("said", [
    "While that gets going, anything else you wanna knock out?",
    "That gets going now.",
    "It's getting going.",
    "That's getting going in the background.",
    "I'm getting that going.",
    "Getting it going now.",
])
def test_the_thing_is_going_is_a_progress_claim(said):
    assert claim_gate.claim_kinds(said) == [PROGRESS]


@pytest.mark.parametrize("said", [
    "Once that gets going, I'll tell you.",
    "When it gets going you'll get a card.",
    "As soon as that gets going I'll let you know.",
    "If that gets going today, great.",
    "I'll get that going.",
    "Want me to get that going?",
    "Let's get that going.",
    "It takes a while to get going.",
    "The conversation is getting going.",
    # codex r1 on #1096: the future and questions were newly blocked
    "I'll be getting that going tomorrow.",
    "Is it getting going?",
    "Am I getting that going?",
    "Should I be getting that going?",
    "Isn't that getting going?",
    "Does that get going on its own?",
    "You're getting that going, right?",
])
def test_the_future_a_condition_or_a_question_is_not(said):
    assert claim_gate.claim_kinds(said) == []


def _blocked(text, backs):
    g = claim_gate.ClaimGate(is_backed=lambda k: k in backs, hold_s=0.0)
    g.feed_transcript(text)
    return g.blocked


def test_with_nothing_running_the_gate_cuts_it_and_with_a_running_start_it_passes():
    said = "While that gets going, anything else you wanna knock out?"
    assert _blocked(said, set())
    assert not _blocked(said, {PROGRESS})


def test_the_invariant_the_new_phrase_never_lets_a_main_blocked_completion_through():
    for x in MAIN_COMPLETIONS:
        assert _blocked(x, {PROGRESS}), x
        for p in ("While that gets going,", "It's getting going;"):
            assert _blocked(f"{p} {x}", {PROGRESS}) and _blocked(f"{x} {p}", {PROGRESS}), (p, x)


ASK = {"query": "map every martial arts gym within fifty miles of the zip code and find their active ads"}
READ_BACK = "I'll start a seat called gym-ad-scan to map every martial arts gym within fifty miles and find active ads."


def test_a_spoken_read_back_of_a_held_start_backs_it_is_going(tmp_path, monkeypatch):
    # the server runs the held start when this utterance ends, so "while that gets going" after the read-back is true
    call = srv.NativeCall(_server(tmp_path, monkeypatch), None, "fleet", "iphone")
    conv = call.binding.conversation_id
    call.server.calls[conv] = call
    tools = call.session.orchestra.tools
    call.session.spoken_turn = "Sure."
    assert tools.execute(call.binding, "r1", "research", json.dumps(ASK))["error"] == "READ_BACK_FIRST"
    assert not call.gate.is_backed(PROGRESS)                           # nothing read back yet
    call.session.spoken_turn = READ_BACK
    assert call.gate.is_backed(PROGRESS)
    tools.new_turn(conv)                                                # the caller spoke: the hold is gone
    assert not call.gate.is_backed(PROGRESS)
