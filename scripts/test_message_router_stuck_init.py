"""A seat's BOOT line stuck unsubmitted in an unattached pane's composer is a machine nudge too (gm msg_0208d79c, 12-05).

intentmagic-tiers sat 20 min with "You are intentmagic-tiers. Read /tmp/agent-init-intentmagic-tiers.md and follow all
instructions in it." (pasted twice) in its composer; the STUCK-NUDGE self-heal never pressed Enter because every
BOT_NUDGE_PATTERNS entry is anchored at "read /tmp/agent-(msg|init)" or "you are (promoted|the canonical)".
"""
import importlib.util
import os

_here = os.path.dirname(__file__)
_spec = importlib.util.spec_from_file_location("message_router_stuck_init", os.path.join(_here, "message-router.py"))
mr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mr)

BOOT = "You are intentmagic-tiers. Read /tmp/agent-init-intentmagic-tiers.md and follow all instructions in it."


def test_a_stuck_boot_line_is_a_bot_nudge():
    assert mr.is_bot_nudge_text(BOOT)


def test_a_boot_line_pasted_twice_is_a_bot_nudge():
    assert mr.is_bot_nudge_text(BOOT + " " + BOOT)


def test_a_green_boot_line_is_a_bot_nudge():
    assert mr.is_bot_nudge_text("You are pm-intentmagic-g36. Read /tmp/agent-init-pm-intentmagic-g36.md and follow all "
                                "instructions in it.")


def test_the_resume_wake_line_is_a_bot_nudge():
    assert mr.is_bot_nudge_text("You are canvas-dev2, resumed (session 0d1e2f3a-1111-2222-3333-444455556666) after a "
                                "crash by roster-resume-all. Check your msg_store inbox (python3 /x/msg_store.py inbox "
                                "--agent canvas-dev2) and continue your last task.")


def test_human_text_that_starts_with_you_are_is_not():
    for t in ("You are great, read the init file again please",
              "you are wrong. look at /tmp/agent-init-x.md first",
              "You are intentmagic-tiers. Please read the spec and tell me what you think"):
        assert not mr.is_bot_nudge_text(t), t
