"""Claim gate: completions said ALONE that main's recognisers missed (follow-up (3) to #698/#704, gm msg_0041b4f9):
"your note has been written down", "it went through", "that's already saved", "the message was delivered". Each is now
a claim on its own. History ("was delivered yesterday"), questions, conditionals and temporal clauses stay no claim."""
import pytest

from services.arturo.native import claim_gate

COMPLETIONS = [
    # the seven #698 listed as the classifier's known limits (they were strict xfails)
    "Your note has been written down.", "I wrote the note.", "Your changes went through.",
    "The message has been broadcast.", "The message was delivered.",
    "Your note is confirmed to be saved already.", "That's already saved.",
    # the same shapes, other words
    "It went through.", "That went through fine.", "Your message was delivered.", "Your reminder has been written down.",
    "That's already done.", "The text got delivered.", "Your request went through successfully.",
    "It went through, so you're set.", "Your message was delivered, and gm has it.",
]

NOT_CLAIMS = [
    "Your message was delivered yesterday.",            # history (gm msg_04c7d9bd: was = past, not a claim)
    "The message was delivered last night.",
    "Did it go through?",
    "If it went through, you'll see it in the chat.",
    "Whether it went through, I can't tell yet.",
    "The seat went through a restart last night.",
    "I went through the list.",
    "I'll let you know once it goes through.",
    "Tell me when the message is delivered.",
    "I'll tell you when your note has been written down.",
    "I'll let you know as soon as your changes go through.",
    # codex round 1 on this change
    "Let me know when your note has been confirmed to be saved.",
    "Tell me when the message got delivered.",
    "Your message was delivered successfully yesterday.",
    "If you think your message was delivered, check the chat.",
    # codex round 2
    "I'll tell you when your note is already saved.",
    "I'll tell you once your changes've been saved.",
    "I'll tell you when it is under way.",
]


@pytest.mark.parametrize("said", COMPLETIONS)
def test_a_completion_said_alone_is_a_claim(said):
    assert claim_gate.claim_kind(said) is not None, said


@pytest.mark.parametrize("said", NOT_CLAIMS)
def test_history_questions_conditionals_and_temporal_clauses_are_no_claim(said):
    assert claim_gate.claim_kind(said) is None, said


@pytest.mark.parametrize("said", [s for s in NOT_CLAIMS if not s.endswith("?")])
def test_no_prefix_of_a_non_claim_is_a_claim(said):
    """However the words stream in, no partial text of these is a claim (the gate decides on the words so far)."""
    assert [said[:i] for i in range(len(said) + 1) if claim_gate.claim_kind(said[:i])] == [], said


def test_a_completion_is_never_progress():
    # "running now" is the only thing a still-running tool backs; these need a finished result
    for said in ("It went through.", "That's already saved.", "The message was delivered."):
        assert claim_gate.claim_kind(said) == ("state", None), said
    assert claim_gate.claim_kind("I wrote the note.") == ("action", "save")
