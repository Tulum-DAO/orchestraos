"""nudge_pane presses Enter on its own nudge when the TUI drew it WRAPPED (#1028 follow-up, gm msg_60277a0e).

The own-text check compared the prompt row alone with the whole nudge. A doorbell longer than the pane is drawn
over two or more rows, so the check failed, no Enter was sent and the line sat typed. Now the composer is read as
rows (the prompt row, then the rows indented to where its text starts) and inject_journal.is_ours_wrapped
accepts them only when they spell EXACTLY our text; a person's words anywhere still refuse.

WRAPPED and LONG_WRAPPED are real captures (tmux capture-pane -p) of a Grok 1.0.122 --minimal pane at 80 columns
with the nudge typed and not yet submitted; the Claude-layout screens are hand-built from a live Claude Code pane's
shape (rule, glyph + no-break space, rule, footer). A wrap at a word drops that space; a long token breaks with nothing dropped.
Fake tmux only; the journal is fenced to a tmp dir."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inject_journal as IJ  # noqa: E402
import nudge_pane as NP  # noqa: E402

DOORBELL = ("[fleet-mail] 1 pending message for grok-seat in msg_store. Read: python3 msg_store.py inbox "
            "--agent grok-seat - then reply/ack each.")
FOOTER = "Grok 4.7 (high) · always-approve · 1.3k / 500k (0%) · ctrl+o transcript"
WRAPPED = ("minimal · /help\n"
           "❯ [fleet-mail] 1 pending message for grok-seat in msg_store. Read: python3\n"
           "  msg_store.py inbox --agent grok-seat - then reply/ack each.\n" + FOOTER + "\n")
LONG = "see /tmp/" + "a" * 150 + "/end now"
LONG_WRAPPED = ("minimal · /help\n"
                "❯ see /tmp/\n"
                "  " + "a" * 78 + "\n"
                "  " + "a" * 72 + "/end\n"
                "  now\n" + FOOTER + "\n")
EMPTY = "minimal · /help\n❯\n" + FOOTER + "\n"


class _R:
    def __init__(self, rc=0, stdout=""):
        self.returncode, self.stdout, self.stderr = rc, stdout, ""


def _screen(monkeypatch, text):
    monkeypatch.setattr(NP, "tmux", lambda *a: _R(0, text if a[0] == "capture-pane" else ""))


# ------------------------------------------------------------------ is_ours_wrapped
@pytest.mark.parametrize("rows,text,want", [
    (["[fleet-mail] 1 pending message for grok-seat in msg_store. Read: python3",
      "msg_store.py inbox --agent grok-seat - then reply/ack each."], DOORBELL, True),
    (["see /tmp/", "a" * 78, "a" * 72 + "/end", "now"], LONG, True),          # no space dropped inside a token
    (["[fleet-mail] 1 pending message for grok-seat in msg_store. Read: python3",
      "msg_store.py inbox --agent grok-seat - then reply/ack each. and also"], DOORBELL, False),   # appended
    (["[fleet-mail] 1 pending message for grok-seat in msg_store. Read: python3",
      "msg_store.py inbox --agent grok-seat - then reply/ack each.", "my own words"], DOORBELL, False),
    (["[fleet-mail] 1 pending message for grok-seat in msg_store. Read: python3",
      "msg_store.py inbox --agent grok-seat - then reply/ack each!"], DOORBELL, False),   # one letter changed
    (["[fleet-mail] 1 pending message for grok-seat in msg_store. Read: python3"], DOORBELL, False),  # missing
    (["hi", "[fleet-mail] 1 pending message for grok-seat in msg_store. Read: python3",
      "msg_store.py inbox --agent grok-seat - then reply/ack each."], DOORBELL, False),   # a draft before ours
    (["[fleet-mail] 1 pending message for grok-seat in msg_store. Read:  python3",
      "msg_store.py inbox --agent grok-seat - then reply/ack each."], DOORBELL, False),   # a spacing edit
    (["", "x"], "x", False),
    (["hello", "", "world"], "hello world", False),                           # a blank row: not a shape we know
    ([], DOORBELL, False),
    (["hello"], "hello", True),                                                # one row = is_ours
    (["hello"], "", False),
])
def test_is_ours_wrapped(rows, text, want):
    assert IJ.is_ours_wrapped(rows, text) is want


# ------------------------------------------------------------------ composer_rows on real captures
def test_composer_rows_reads_a_real_two_row_wrap_and_stops_at_the_footer(monkeypatch):
    _screen(monkeypatch, WRAPPED)
    assert NP.composer_rows("grok-seat") == [
        "[fleet-mail] 1 pending message for grok-seat in msg_store. Read: python3",
        "msg_store.py inbox --agent grok-seat - then reply/ack each."]


def test_composer_rows_reads_a_real_long_token_wrap(monkeypatch):
    _screen(monkeypatch, LONG_WRAPPED)
    assert NP.composer_rows("grok-seat") == ["see /tmp/", "a" * 78, "a" * 72 + "/end", "now"]


def test_composer_rows_none_without_a_composer(monkeypatch):
    _screen(monkeypatch, "$ ls\nfile\n")
    assert NP.composer_rows("bash-pane") is None
    monkeypatch.setattr(NP, "tmux", lambda *a: _R(1))
    assert NP.composer_rows("gone") is None


@pytest.mark.parametrize("screen,text,want", [
    (WRAPPED, DOORBELL, True),
    (LONG_WRAPPED, LONG, True),
    (WRAPPED.replace("reply/ack each.", "reply/ack each. please"), DOORBELL, False),
    (WRAPPED.replace(FOOTER, "  and my words\n" + FOOTER), DOORBELL, False),       # a third row of a person's
    ("❯ hello\n" + FOOTER + "\n", "hello", True),                                  # one row still matches
    # review r4: a row indented deeper than the text is not a continuation of ours
    (WRAPPED.replace(FOOTER, "      an indented line of a person's\n" + FOOTER), DOORBELL, False),
    # a Claude-style layout: a rule under the composer, then a footer at column 2
    ("❯ [fleet-mail] 1 pending message for grok-seat in msg_store. Read: python3\n"
     "  msg_store.py inbox --agent grok-seat - then reply/ack each.\n" + "\u2500" * 80 + "\n"
     "  ? for shortcuts\n", DOORBELL, True),
    ("❯ hello\n" + "\u2500" * 80 + "\n  ? for shortcuts\n", "hello", True),
    # grok r1: an EXACT one-row nudge with a person's row under it, indented to the text column
    ("❯ hello\n  and my words\n" + FOOTER + "\n", "hello", False),
    # review r5: blank rows inside a person's draft do not hide the words after them
    ("❯ hello\n\n  my words\n" + FOOTER + "\n", "hello", False),
    ("❯ hello\n\n\n  my words\n" + FOOTER + "\n", "hello", False),
    ("❯ hello\n\n" + FOOTER + "\n", "hello", True),                              # a blank then the footer
    # Claude Code's real layout: a rule, the glyph + a no-break space, a rule, the footer at column 2
    ("\u2500" * 80 + "\n❯\u00a0hello\n" + "\u2500" * 80 + "\n  \u23f5\u23f5 bypass permissions on\n", "hello", True),
])
def test_shows_ours(monkeypatch, screen, text, want):
    _screen(monkeypatch, screen)
    assert NP._shows_ours("grok-seat", text) is want


# ------------------------------------------------------------------ the nudge path end to end
def _drive(monkeypatch, tmp_path, after_typing, after_enter, text=DOORBELL):
    """_nudge_unlocked on a fake pane: EMPTY before typing, `after_typing` once the text is sent, `after_enter`
    once an Enter is sent. Returns (rc, the send-keys calls)."""
    monkeypatch.setenv("WATCH_GATEWAY_INJECT_JOURNAL_DIR", str(tmp_path / "journal"))
    state = {"screen": EMPTY}
    sent = []

    def tmux(*a):
        if a[0] == "capture-pane":
            return _R(0, state["screen"])
        if a[0] == "send-keys":
            sent.append(a[3:])
            if a[3:] == ("Enter",):
                state["screen"] = after_enter
            elif a[3:] == ("C-u",):
                state["screen"] = EMPTY
            else:
                state["screen"] = after_typing
        return _R(0)
    monkeypatch.setattr(NP, "tmux", tmux)
    monkeypatch.setattr(NP, "attached", lambda s: False)
    monkeypatch.setattr(NP.time, "sleep", lambda s: None)
    return NP._nudge_unlocked("grok-seat", text, settle=0), sent


def test_a_wrapped_nudge_gets_its_enter_and_submits(monkeypatch, tmp_path):
    rc, sent = _drive(monkeypatch, tmp_path, WRAPPED, EMPTY)
    assert rc == 0
    assert sent == [(DOORBELL,), ("Enter",)]


def test_a_wrapped_nudge_with_a_persons_words_gets_no_enter(monkeypatch, tmp_path):
    rc, sent = _drive(monkeypatch, tmp_path, WRAPPED.replace("reply/ack each.", "reply/ack each. my words"), EMPTY)
    assert rc == 1
    assert sent == [(DOORBELL,)]                                   # typed, then nothing: no Enter, no C-u


def test_a_one_row_nudge_with_a_persons_row_under_it_gets_no_enter(monkeypatch, tmp_path):
    """grok r1: the prompt row equals our whole nudge, but a person's row sits under it."""
    rc, sent = _drive(monkeypatch, tmp_path, "❯ hello\n  and my words\n" + FOOTER + "\n", EMPTY, text="hello")
    assert rc == 1
    assert sent == [("hello",)]


def test_an_empty_prompt_row_with_a_persons_text_under_it_refuses_before_typing(monkeypatch, tmp_path):
    """review r5: a draft whose first line is empty passes the prompt-row check; the rows under it refuse."""
    monkeypatch.setenv("WATCH_GATEWAY_INJECT_JOURNAL_DIR", str(tmp_path / "journal"))
    sent = []
    screen = "minimal · /help\n❯\n  my words\n" + FOOTER + "\n"
    monkeypatch.setattr(NP, "tmux", lambda *a: sent.append(a) or _R(0, screen if a[0] == "capture-pane" else ""))
    monkeypatch.setattr(NP, "attached", lambda s: False)
    assert NP._nudge_unlocked("grok-seat", "hello", settle=0) == 2
    assert not [a for a in sent if a[0] == "send-keys"]


def test_a_wrapped_nudge_that_stays_is_retried_then_cleared(monkeypatch, tmp_path):
    rc, sent = _drive(monkeypatch, tmp_path, WRAPPED, WRAPPED)     # Enter does nothing: still our text
    assert rc == 1
    assert sent[0] == (DOORBELL,) and sent[-1] == ("C-u",) and ("Enter",) in sent
