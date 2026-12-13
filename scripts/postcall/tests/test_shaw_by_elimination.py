"""Shaw by elimination (gm standing fact: Shaw is a diarized speaker in every recording; the question
is WHICH label, never whether). When exactly one label is generic and every other label is a person
who introduces themself by that name in their own turn (not Shaw, not a near-name of him), the generic
label is Shaw without a quoted proof. A Pocket name alone no longer counts (SPEC_which-voice-recovery.md
section 1, codex r1 #1): Pocket can put an attendee's name on Shaw's voice; such calls get a
"which voice is you?" question instead.

All data is synthetic."""
import dataclasses
import os

import pytest

from postcall import extract, sources

TWO = """# Synthetic

## Transcript

**SPEAKER_00** _[00:01]_
Thanks for making time today.

**Dana Reyes** _[00:06]_
Happy to, this is Dana Reyes. I will send the API docs tomorrow.

**SPEAKER_00** _[00:10]_
I'll send you the pricing deck by Friday.
"""


@pytest.fixture
def base(fixture_dir):
    return sources.load_pocket(os.path.join(fixture_dir, "pocket", "two-party-call"))


def _ground(call, label="SPEAKER_00", evidence=""):
    item = {"owner": "shaw", "kind": "commitment", "quote": "I'll send you the pricing deck by Friday.",
            "commitment_text": "Send the pricing deck", "counterpart": "Dana Reyes"}
    return extract.ground(call, extract.Extraction(ok=True, raw={"shaw_label": label,
                                                                  "shaw_label_evidence": evidence,
                                                                  "items": [item]}))


def test_lone_generic_label_beside_named_people_is_shaw(base, monkeypatch):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Shaw Cole,Shaw")
    items = _ground(dataclasses.replace(base, transcript=TWO))
    assert [(i.owner, i.speaker) for i in items] == [("shaw", "SPEAKER_00")]


def test_a_pocket_name_without_a_self_introduction_does_not_eliminate(base, monkeypatch):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Shaw Cole,Shaw")
    t = TWO.replace("Happy to, this is Dana Reyes.", "Happy to.")
    with pytest.raises(extract.AttributionError):
        _ground(dataclasses.replace(base, transcript=t))


def test_being_addressed_by_name_does_not_bind_a_label(base, monkeypatch):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Shaw Cole,Shaw")
    t = TWO.replace("Happy to, this is Dana Reyes.", "Happy to.").replace(
        "Thanks for making time today.", "Dana Reyes, thanks for making time today.")
    with pytest.raises(extract.AttributionError):
        _ground(dataclasses.replace(base, transcript=t))


def test_a_near_name_of_shaw_never_counts_as_another_person(base, monkeypatch):
    """The "Sean" pattern (Shaw 12-13): a person talked ABOUT, never on the call, as a Pocket label."""
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Shaw Cole,Shaw")
    t = TWO.replace("**Dana Reyes**", "**Sean**").replace("this is Dana Reyes", "this is Sean")
    with pytest.raises(extract.AttributionError):
        _ground(dataclasses.replace(base, transcript=t))


def test_two_generic_labels_still_need_proof(base, monkeypatch):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Shaw Cole,Shaw")
    t = TWO + "\n**SPEAKER_02** _[00:20]_\nSure.\n"
    with pytest.raises(extract.AttributionError):
        _ground(dataclasses.replace(base, transcript=t))


def test_elimination_needs_shaw_names_configured(base):
    with pytest.raises(extract.AttributionError):
        _ground(dataclasses.replace(base, transcript=TWO))


def test_claiming_the_named_person_is_not_rescued_by_elimination(base, monkeypatch):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Shaw Cole,Shaw")
    with pytest.raises(extract.AttributionError):
        _ground(dataclasses.replace(base, transcript=TWO), label="Dana Reyes")


def test_a_generic_label_only_call_still_needs_proof(base, monkeypatch):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Shaw Cole,Shaw")
    t = TWO.replace("**Dana Reyes**", "**SPEAKER_01**")
    with pytest.raises(extract.AttributionError):
        _ground(dataclasses.replace(base, transcript=t))


def test_a_generic_named_label_like_unknown_speaker_does_not_count_as_a_person(base, monkeypatch):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Shaw Cole,Shaw")
    t = TWO.replace("**Dana Reyes**", "**Unknown Speaker 1**")
    with pytest.raises(extract.AttributionError):
        _ground(dataclasses.replace(base, transcript=t))


def test_elimination_end_to_end_verifies_and_rejects_a_participant_quote_claimed_as_shaw(base, monkeypatch):
    """Codex on #756: ground -> resolve -> apply_trust. Shaw's own line verifies; Dana's line claimed as
    a Shaw item is dropped in ground (owner/speaker mismatch)."""
    from postcall import participants
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Shaw Cole,Shaw")
    call = dataclasses.replace(base, transcript=TWO)
    shaw_item = {"owner": "shaw", "kind": "commitment", "quote": "I'll send you the pricing deck by Friday.",
                 "commitment_text": "Send the pricing deck", "counterpart": "Dana Reyes"}
    stolen = {"owner": "shaw", "kind": "commitment", "quote": "I will send the API docs tomorrow.",
              "commitment_text": "Send the API docs", "counterpart": "Dana Reyes"}
    raw = {"shaw_label": "SPEAKER_00", "shaw_label_evidence": "", "items": [shaw_item, stolen]}
    items = extract.ground(call, extract.Extraction(ok=True, raw=raw))
    assert [i.speaker for i in items] == ["SPEAKER_00"]
    roster = participants.resolve(call, raw, [], shaw_emails={"shaw@example.com"})
    assert roster.verified_names == {"Dana Reyes"}
    assert [i.trust for i in participants.apply_trust(items, roster)] == ["verified"]
