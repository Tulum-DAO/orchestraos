"""RED-first (residual of #861): a gm_command hand-over backed ANY "I asked / told" claim, so "I asked the iOS seat to
fix it" or "I've asked my deep brain for a summary" (real call lines; no such tool ran) passed once gm had the question.
Only a claim that names gm ("I asked gm", "I've asked the GM", "I passed it on to gm") is backed by the hand-over. While
the words stream in, "I asked" with the recipient not yet said is held open, never withdrawn before "gm" arrives
(call native-ad3d59941eb6)."""
from services.arturo.native import claim_gate
from services.arturo.native.tests.test_native_claim_gm_asked import HANDED, _gm

ASK = ("action", "message", "ask")


def _streamed(t, b, since, line):
    """Feed `line` word by word; returns (blocked at the end, first prefix that blocked)."""
    gate = claim_gate.ClaimGate(is_backed=lambda k: t.backed(b.conversation_id, since, k))
    said, first = "", None
    for word in line.split(" "):
        said += word + " "
        gate.feed_transcript(word + " ")
        if gate.blocked and first is None:
            first = said.strip()
    return gate.blocked, first


def test_naming_gm_is_backed_by_the_hand_over(tmp_path):
    t, b, since = _gm(tmp_path, HANDED)
    for line in ("I asked gm.", "I've asked the GM.", "I've asked the GM for the card status.",
                 "I told the GM about it.", "I've also asked the General Manager to investigate.",
                 "I passed it on to gm.", "I've asked G.M. to look.", "Done: I asked gm"):
        blocked, first = _streamed(t, b, since, line)
        assert not blocked, (line, first)


def test_another_recipient_is_not_backed_by_a_gm_hand_over(tmp_path):
    t, b, since = _gm(tmp_path, HANDED)
    for line in ("I've asked the iOS seat to fix it.", "I've asked my deep brain for a summary.",
                 "I asked them to look.", "I told the designer.", "I passed it on to the team.",
                 "I asked gm and told the designer.",
                 "I asked gm but told the designer to wait.", "I asked gm and have told the designer.",
                 "I asked gm, asked the designer, and asked the team.", "I asked gm; told the team.",
                 "I asked gm and have since told the designer.", "I asked gm and later asked the designer.",
                 "I asked gm's assistant to investigate.", "I asked gm\u2019s assistant to investigate.",
                 "I asked gm-bot to look.", "I asked gm, Then told the designer.",
                 "I asked gm and on Monday told the designer.", "I asked gm and the designer was told.",
                 "I've asked my deeper reasoning to explain it."):
        blocked, _ = _streamed(t, b, since, line)
        assert blocked, line


def test_a_bare_ask_that_ends_its_sentence_is_not_backed(tmp_path):
    t, b, since = _gm(tmp_path, HANDED)
    for line in ("I've asked.", "I asked, and it is on its way.", "Okay. I told it."):
        blocked, _ = _streamed(t, b, since, line)
        assert blocked, line


def test_the_recipient_still_to_come_is_held_open_not_withdrawn(tmp_path):
    t, b, since = _gm(tmp_path, HANDED)
    blocked, first = _streamed(t, b, since, "I've asked the iOS seat.")
    assert first == "I've asked the iOS"                   # not at "I've asked" nor at "the": only once iOS is said


def test_someone_elses_ask_does_not_untag_it(tmp_path):
    t, b, since = _gm(tmp_path, HANDED)
    for line in ("I asked gm, as you asked.", "You asked me to check, so I asked gm.",
                 "I've asked the GM what they told me about it.",
                 "I asked gm about the card he asked for.",
                 "I asked gm what we asked for.", "I've asked our GM to look."):
        blocked, first = _streamed(t, b, since, line)
        assert not blocked, (line, first)


def test_tags():
    def tags(s):
        return claim_gate.tag_ask(claim_gate.claim_kinds(s), s)
    assert tags("I've asked the GM") == [ASK]
    assert tags("I've asked the") == [ASK]                  # recipient still coming
    assert tags("I've asked") == [ASK]
    assert tags("I passed it on to") == [ASK]
    assert tags("I've also asked the General") == [ASK]
    assert tags("I've asked the iOS seat") == [("action", "message")]
    assert tags("I've asked my deep brain") == [("action", "message")]
    assert tags("I've asked.") == [("action", "message")]
    assert tags("I asked gm and told the designer") == [("action", "message")]
