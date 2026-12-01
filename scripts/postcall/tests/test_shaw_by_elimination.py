"""Shaw by elimination (gm standing fact: Shaw is a diarized speaker in every recording; the question
is WHICH label, never whether). When exactly one label is generic and every other label is a
person Pocket named who is not Shaw, the generic label is Shaw without a quoted proof. Found in the
11-30 backfill: SPEAKER_00 + "Sanjay", SPEAKER_00 + "Osman", with no self-introduction.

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
Happy to. I will send the API docs tomorrow.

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
