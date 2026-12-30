"""profile_switcher.detect_exhaustion_text: the NEWEST phrase wins. A 'limit reached' line that
stays in the scrollback after a later 'Usage limit reset' line is not exhaustion (live
green_quota.pane_text_quota reads this: a stale line re-held the prewarm seam every beat)."""
import scripts.profile_switcher as ps

AFTER_RESET = """  ⎿  You've hit your session limit · resets 6:20pm (America/New_York)

● Usage limit reached · continuing automatically at 6:20pm · esc or type to cancel

● Usage limit reset · continuing automatically

❯ 
"""


def test_a_reset_line_after_the_reached_line_is_not_exhausted():
    assert ps.detect_exhaustion_text(AFTER_RESET)[0] is False


def test_a_reached_line_after_a_reset_line_is_exhausted():
    text = ("● Usage limit reset · continuing automatically\n"
            "● Usage limit reached · continuing automatically at 6:20pm\n")
    assert ps.detect_exhaustion_text(text)[0] is True


def test_reached_alone_is_still_exhausted():
    assert ps.detect_exhaustion_text("● Usage limit reached · continuing automatically at 6:20pm\n")[0] is True
    assert ps.detect_exhaustion_text("You've reached your usage limit")[0] is True


def test_a_percent_readout_is_never_exhausted():
    assert ps.detect_exhaustion_text("You've used 99% of your weekly limit · Usage limit reached")[0] is False
    assert ps.detect_exhaustion_text("nothing here")[0] is False
