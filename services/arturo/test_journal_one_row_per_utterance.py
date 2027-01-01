"""RED-first: one caller utterance is one journal row.

ElevenLabs sends the same utterance as a partial and then in full, and re-sends it; each request journaled its own
user row, so the call's journal (and everything built from it: the digest, the call card) showed the same sentence
two to four times (2027-01-01 call vc_f980737b1b77fbfa). A user row that repeats or extends the caller's previous
row, with nothing said by Arturo in between, replaces that row with the fuller text."""
import json

import pytest

from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared fixture

PARTIAL = "The reason I'm saying that is because you keep responding with the phrase on it"
FULL = PARTIAL + ", but that phrase doesn't appear in your transcript. I just see something canned."


@pytest.fixture()
def J(P, tmp_path, monkeypatch):
    vc = tmp_path / "voice-calls"
    vc.mkdir()
    monkeypatch.setattr(P, "VOICE_CALLS_DIR", vc)
    (vc / "vc_jdedup.json").write_text(json.dumps({"call_id": "vc_jdedup", "status": "live", "turns": []}))

    def rows():
        return [(t["role"], t["text"]) for t in json.loads((vc / "vc_jdedup.json").read_text())["turns"]]
    P._rows = rows
    return P


def test_a_partial_then_its_full_text_is_one_row(J):
    J._journal_append("vc_jdedup", "user", PARTIAL)
    J._journal_append("vc_jdedup", "user", FULL)
    assert J._rows() == [("user", FULL)]


def test_a_resent_full_text_after_the_full_one_stays_one_row(J):
    J._journal_append("vc_jdedup", "user", FULL)
    J._journal_append("vc_jdedup", "user", PARTIAL)          # a late, shorter re-send never shortens the row
    J._journal_append("vc_jdedup", "user", FULL)
    assert J._rows() == [("user", FULL)]


def test_an_answer_in_between_keeps_both_rows(J):
    J._journal_append("vc_jdedup", "user", PARTIAL)
    J._journal_append("vc_jdedup", "arturo", "Here's what I found.")
    J._journal_append("vc_jdedup", "user", FULL)
    assert [r for r, _ in J._rows()] == ["user", "arturo", "user"]


def test_a_different_sentence_is_its_own_row(J):
    J._journal_append("vc_jdedup", "user", "Was that something the partner asked for?")
    J._journal_append("vc_jdedup", "user", "Is that something the partner asked for?")
    assert len(J._rows()) == 2


def test_a_short_reply_never_swallows_the_next(J):
    J._journal_append("vc_jdedup", "user", "Yes")
    J._journal_append("vc_jdedup", "user", "Yes and also tell the project seat")
    assert len(J._rows()) == 2


def test_the_row_keeps_its_first_time(J):
    J._journal_append("vc_jdedup", "user", PARTIAL)
    first_ts = json.loads((J.VOICE_CALLS_DIR / "vc_jdedup.json").read_text())["turns"][0]["ts"]
    J._journal_append("vc_jdedup", "user", FULL)
    row = json.loads((J.VOICE_CALLS_DIR / "vc_jdedup.json").read_text())["turns"][0]
    assert row["ts"] == first_ts and row["text"] == FULL


def test_sentences_in_another_script_are_told_apart(J):
    J._journal_append("vc_jdedup", "user", "Please translate 猫")
    J._journal_append("vc_jdedup", "user", "Please translate 狗")
    J._journal_append("vc_jdedup", "user", "Please translate दिन")
    J._journal_append("vc_jdedup", "user", "Please translate दान")
    assert len(J._rows()) == 4


def test_an_unreadable_row_time_never_raises_and_never_merges(J):
    p = J.VOICE_CALLS_DIR / "vc_jdedup.json"
    for bad in ("not a time", 10 ** 400, [1]):
        p.write_text(json.dumps({"call_id": "vc_jdedup", "status": "live",
                                 "turns": [{"role": "user", "text": PARTIAL, "ts": bad}]}))
        J._journal_append("vc_jdedup", "user", FULL)
        assert [t for _, t in J._rows()] == [PARTIAL, FULL], bad
