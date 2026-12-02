"""Pocket's category is advisory (Shaw 2026-11-27: the follow-up runs "every time a pocket recording
lands (and is diarized)"). Pocket labels real 17-32 min diarized calls "fragment", and "pitch-inbound"
is a call too. A diarized recording with two or more voices is a conversation whatever its label;
ad/media stay skipped unless Shaw is a named speaker. The duration floor still applies.

All data is synthetic."""
import dataclasses
import os

import pytest

from postcall import sources

TWO_VOICES = """# Synthetic

## Transcript

**SPEAKER_00** _[00:01]_
Thanks for joining.

**Dana Reyes** _[00:06]_
Happy to be here.
"""

ONE_VOICE = """# Synthetic

## Transcript

**SPEAKER_00** _[00:01]_
Note to self: call the bank.
"""


@pytest.fixture
def base(fixture_dir):
    return sources.load_pocket(os.path.join(fixture_dir, "pocket", "two-party-call"))


def _call(base, category, transcript=TWO_VOICES, diarized=True, duration=1400.0):
    return dataclasses.replace(base, category=category, transcript=transcript, diarized=diarized,
                               duration_s=duration)


def test_diarized_two_voice_fragment_is_a_conversation(base):
    assert sources.below_floor(_call(base, "fragment")) is None


def test_pitch_inbound_is_a_call(base):
    assert sources.below_floor(_call(base, "pitch-inbound")) is None


def test_one_voice_fragment_is_still_skipped(base):
    assert sources.below_floor(_call(base, "fragment", transcript=ONE_VOICE)) == "category fragment"


def test_undiarized_fragment_is_still_skipped(base):
    assert sources.below_floor(_call(base, "fragment", diarized=False)) == "category fragment"


def test_short_two_voice_fragment_still_hits_the_duration_floor(base):
    assert sources.below_floor(_call(base, "fragment", duration=90.0)).startswith("duration")


@pytest.mark.parametrize("cat", ["media", "ad"])
def test_ad_or_media_with_two_voices_is_still_skipped(base, cat):
    assert sources.below_floor(_call(base, cat)) == f"category {cat}"


@pytest.mark.parametrize("cat", ["media", "ad"])
def test_ad_or_media_with_shaw_as_a_named_speaker_is_a_conversation(base, monkeypatch, cat):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Shaw Cole,Shaw")
    t = TWO_VOICES.replace("**SPEAKER_00**", "**Shaw Cole**")
    assert sources.below_floor(_call(base, cat, transcript=t)) is None


@pytest.mark.parametrize("duration,runs", [(119.0, False), (120.0, True)])
def test_duration_floor_boundary_for_a_two_voice_fragment(base, duration, runs):
    assert (sources.below_floor(_call(base, "fragment", duration=duration)) is None) is runs
