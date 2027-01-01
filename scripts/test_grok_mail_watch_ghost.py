"""grok_mail_watch reads Grok's --minimal suggestion ghost as an empty composer (#1028).

Grok Build --minimal draws a predicted next prompt after the glyph in dim italic (ESC[2;3m). The
composer is empty: Enter on it submits nothing. The watcher read that ghost as a person's draft and
held every nudge as "composer-has-text", so a seat's mail piled up for hours. Text a person typed
is drawn plain. The screens below copy the shapes of real captures (tmux capture-pane -e) of a
Grok 1.0.122 --minimal pane at 80 columns. Fake tmux only."""
import re
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import grok_mail_watch as GMW  # noqa: E402

FOOTER_ABOVE = "\x1b[2mWorked for 6m11s\x1b[0m\n\x1b[2mminimal · /help\n"
FOOTER_BELOW = ("\n\x1b[0mGrok 4.7 (high)\x1b[2m · \x1b[0malways-approve\x1b[2m · \x1b[0m"
                "338k / 500k (68%)\x1b[2m · \x1b[0mctrl+o transcript")
GHOST = ("\x1b[0m❯ \x1b[2;3m[fleet-mail] 1 pending message for grok-seat in msg_store. "
         "Read: python3 msg_st…")
TYPED = "\x1b[0m❯ hello typed draft"


def _screen(composer_line: str) -> str:
    return FOOTER_ABOVE + composer_line + FOOTER_BELOW


def _fake_tmux(monkeypatch, ansi: str, clients: str = ""):
    plain = re.sub(r"\x1b\[[0-9;]*m", "", ansi)

    def tmux(*args):
        if args and args[0] == "capture-pane":
            return types.SimpleNamespace(returncode=0, stdout=ansi if "-e" in args else plain)
        if args and args[0] == "display":
            return types.SimpleNamespace(returncode=0, stdout="0\n")
        if args and args[0] == "list-clients":
            return types.SimpleNamespace(returncode=0, stdout=clients)
        return types.SimpleNamespace(returncode=0, stdout="")
    monkeypatch.setattr(GMW, "tmux", tmux)


@pytest.mark.parametrize("line,want", [
    (GHOST, True),                                                    # the ghost: dim italic
    (TYPED, False),                                                   # a person's draft: plain
    ("\x1b[0m❯ \x1b[2m[a dim chip alone", False),                  # dim without italic is not the ghost (r2)
    ("\x1b[0m❯ \x1b[3m[an italic word someone typed", False),     # italic alone is not the ghost
    ("\x1b[0m❯ \x1b[38;5;2;3mgreen italic typed", False),         # colour 2 is not SGR 2
    ("\x1b[0m❯ \x1b[38;2;2;3;2mtruecolour typed text", False),    # 38;2;r;g;b args are skipped
    ("\x1b[0m❯ \x1b[2;3m\x1b[22mdim switched off", False),        # 22 ends dim
    ("\x1b[0m❯ \x1b[2;3m\x1b[23mitalic switched off", False),     # 23 ends italic
    ("\x1b[0m❯ \x1b[2;3m\x1b[0mreset after the ghost style", False),  # 0 resets
    ("\x1b[0m❯ \x1b[2;3m\x1b[mbare reset", False),                 # ESC[m is a reset
    ("\x1b[0m❯ \x1b[38;5;240mSome gray hint", True),              # the boxed gray hint stands
    ("\x1b[0m❯ \x1b[38;5;240m[a gray hint with a bracket", True), # ...whatever its first character
    ("\x1b[0m❯ ", True),                                         # empty
    # review r1: ONE plain character anywhere means a person typed (a draft after a dim chip)
    ("\x1b[0m❯ \x1b[2;3m[Pasted text #1 +20 lines]\x1b[0m please also fix", False),
    ("\x1b[0m❯ \x1b[2;3mghost text\x1b[0m   ", True),              # trailing blanks after a reset
    ("\x1b[2;3m❯ ghost carried from before the glyph", True),     # state carried in from the line
    ("\x1b[2;3m❯ \x1b[0mplain after a dim glyph", False),
    ("\x1b[2;3m❯ \x1b[0;4:3mtypo draft", False),                  # an unparsed escape fails closed
    ("\x1b[0m❯ \x1b[2;3mghost \x1b]8;;https://x.test\x07link", False),  # OSC 8: fail closed
    # review r2: the gray rule reads every character too
    ("\x1b[0m❯ \x1b[38;5;240m[Pasted text #1 +20 lines]\x1b[39m please also fix", False),
    ("\x1b[0m❯ \x1b[38;5;240m\x1b[39m[typed after a gray reset", False),
    ("\x1b[0m❯ \x1b[38;5;240m\x1b[0;4:3mtypo draft", False),     # an unparsed escape after gray
    ("\x1b[0m❯ \x1b[38;5;240mgray \x1b[37mthen white", False),   # another foreground ends gray
    # review r3: gray set before the glyph does not count; other foregrounds end gray
    ("\x1b[38;5;240m❯ typed in a gray theme", False),
    ("\x1b[0m❯ \x1b[38;5;240mgray \x1b[92mthen bright green", False),
    ("\x1b[0m❯ \x1b[38;5;240mgray \x1b[38;5;100mthen colour 100", False),
    ("\x1b[0m❯ \x1b[38;5;240mgray \x1b[38;2;9;9;9mthen truecolour", False),
])
def test_placeholder_reader_on_minimal_composer_shapes(monkeypatch, line, want):
    _fake_tmux(monkeypatch, _screen(line))
    assert GMW.composer_is_placeholder("grok-seat") is want


def test_boxed_build_anything_placeholder_unchanged(monkeypatch):
    _fake_tmux(monkeypatch, "╭──╮\n│ ❯ Build anything │\n╰──╯")
    assert GMW.composer_is_placeholder("grok-seat") is True


def _idle(monkeypatch):
    monkeypatch.setattr(GMW, "turn_state", lambda s: {"state": "idle"})


def test_pane_blocker_lets_a_nudge_through_over_the_ghost(monkeypatch):
    _idle(monkeypatch)
    _fake_tmux(monkeypatch, _screen(GHOST))
    assert GMW.pane_blocker("grok-seat", 4.0) is None


def test_pane_blocker_still_holds_on_a_typed_draft(monkeypatch):
    _idle(monkeypatch)
    _fake_tmux(monkeypatch, _screen(TYPED))
    assert GMW.pane_blocker("grok-seat", 4.0) == "composer-has-text"
