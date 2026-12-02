"""A ticks + own-words answer to a Claude multi-select lands whole, or reports which step did not (gm msg_d0e51e99).

The 12-01 lab (card apr_ae3f75a5 on a lab seat, from the dashboard): one batch {part 0, ns 1+2, text "and a mango"}.
The replay typed the own words first, then the digit toggles 1 and 2 did not land and nothing was submitted; the
gateway still answered 200 and the fallback re-delivered the answer three times.

The pane below is Claude Code 2.1.284's own screen for that menu, rendered as text and parsed by the REAL
agent-status parser, so every read the replay makes goes through the same code as on a live seat. Its layout
(the bare "Submit" row under the own-words row, which the parser folds into that row's detail; the review screen
that lists "→ Apple, Banana, and a mango") was captured from a scratch Claude Code 2.1.284 on a private tmux
server on 2026-12-02. Every key the replay sends is applied the way that CLI applied it there: a digit toggles its
box, Enter on the own-words row ticks it and opens the field, typed text lands in the field, an arrow closes the
field, Right goes to the review screen, Enter on "1. Submit answers" submits. `drop` loses chosen keys, the way the
lab seat lost its two digits.
"""
import importlib.util
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import watch_gateway as G

_spec = importlib.util.spec_from_file_location("agent_status_for_batch", os.path.join(_HERE, "agent-status.py"))
_AS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_AS)

RULE = "─" * 80
OPTIONS = [("1", "Apple", "test option one"), ("2", "Banana", "test option two"),
           ("3", "Cherry", "test option three")]
QUESTION = "LAB which fruits?"


class ClaudeAUQ:
    """One multi-select question, as Claude Code 2.1.284 draws and drives it."""

    def __init__(self, drop=()):
        self.checked = set()
        self.cursor = 1
        self.text = ""
        self.editing = False
        self.review = False
        self.submitted = None
        self.drop = list(drop)          # keys to lose, in order: ("1", "2") loses the first "1" and "2"
        self.sent = []

    def _row(self, n, label, detail=None):
        mark = "✔" if n in self.checked else " "
        lead = "❯" if (self.cursor == int(n) and not self.review) else " "
        out = [f"{lead} {n}. [{mark}] {label}"]
        if detail:
            out.append(f"         {detail}")
        return out

    def lines(self):
        tab = "☒" if self.checked else "☐"
        head = [RULE, f"←  {tab} Fruits  ✔ Submit  →", ""]
        if self.review:
            picked = [lab for n, lab, _ in OPTIONS if n in self.checked]
            if "4" in self.checked and self.text:
                picked.append(self.text)
            return head + ["Review your answers", "", f" ● {QUESTION}", f"   → {', '.join(picked)}", "",
                           "Ready to submit your answers?", "", "❯ 1. Submit answers", "  2. Cancel", "",
                           "Enter to select · ↑/↓ to navigate · Esc to cancel"]
        body = [QUESTION, ""]
        for n, lab, det in OPTIONS:
            body += self._row(n, lab, det)
        body += self._row("4", self.text or "Type something")
        body += ["     Submit", RULE, "  5. Chat about this", "", "Enter to select · ↑/↓ to navigate · Esc to cancel"]
        return head + body

    def read(self):
        if self.submitted is not None:
            return None
        return _AS.parse_pending_menu(self.lines())

    def key(self, k):
        self.sent.append(k)
        if k in self.drop:
            self.drop.remove(k)
            return True                 # tmux took it; the pane never showed it
        if self.review:
            if k == "Enter":
                picked = sorted(self.checked - {"4"})
                self.submitted = {"ns": picked, "text": self.text if "4" in self.checked else None}
            elif k == "Left":
                self.review = False
            return True
        if self.editing:
            if k in ("Up", "Down"):
                self.editing = False
                self.cursor += -1 if k == "Up" else 1
            elif k == "Right":
                pass                    # inside the field an arrow moves the caret
            elif k not in ("Enter", "Escape"):
                self.text += k          # a digit typed into the open field is text, not a toggle
            return True
        if k.isdigit() and k in {"1", "2", "3"}:
            self.checked ^= {k}
        elif k == "Down":
            self.cursor = min(4, self.cursor + 1)
        elif k == "Up":
            self.cursor = max(1, self.cursor - 1)
        elif k == "Enter" and self.cursor == 4:
            self.checked.add("4")
            self.editing = True
        elif k == "Right":
            self.review = True
        return True

    def type(self, text):
        self.sent.append(("type", text))
        if self.editing:
            self.text += text
        return True


ANSWER = [{"part": 0, "ns": ["1", "2"], "text": "and a mango"}]


def _replay(pane, answers=ANSWER):
    return G.menu_batch_submit("lab-seat", answers=answers, armed=True, read_fn=pane.read,
                               key_fn=pane.key, type_fn=pane.type, settle_s=0)


def test_the_parser_reads_this_pane_as_the_lab_did():
    """The pane shape this file stands on: the Submit row folds into the own-words row's detail."""
    pane = ClaudeAUQ()
    pane.checked, pane.text = {"4"}, "and a mango"
    menu = pane.read()
    opts = {o["n"]: o for o in menu["parts"][0]["options"]}
    assert opts["4"]["label"] == "and a mango" and opts["4"].get("detail") == "Submit"
    assert menu["parts"][0]["select"] == "multi" and menu["tab_state"] == [{"label": "Fruits", "answered": True}]


def test_ticks_and_own_words_land_whole_and_submit():
    pane = ClaudeAUQ()
    ok, info = _replay(pane)
    assert ok and info.get("submitted"), info
    assert pane.submitted == {"ns": ["1", "2"], "text": "and a mango"}


def test_the_ticks_go_before_the_field_is_opened():
    """Digits first: nothing is ever pressed while the own-words field is open."""
    pane = ClaudeAUQ()
    _replay(pane)
    first_enter = pane.sent.index("Enter")
    assert [k for k in pane.sent[:first_enter] if k in ("1", "2")] == ["1", "2"]


def test_a_tick_that_does_not_land_stops_the_replay_before_submit():
    """The 12-01 lab: both digits lost. Nothing may be submitted, and the reason names the digit."""
    pane = ClaudeAUQ(drop=("1", "2"))
    ok, info = _replay(pane)
    assert not ok and pane.submitted is None, info
    assert info["reason"] == "toggle_not_landed" and info.get("n") == "1", info
    assert "Right" not in pane.sent and ("type", "and a mango") not in pane.sent


def test_a_tick_is_pressed_once_never_retried():
    """A slow pane must not get a second press that would untick the first one."""
    pane = ClaudeAUQ(drop=("2",))
    _replay(pane)
    assert pane.sent.count("2") == 1


def test_the_review_screen_must_show_exactly_the_answer_before_enter():
    """A screen that drifted after the per-part checks (a tick lost on the way to Review) is not submitted."""
    pane = ClaudeAUQ()
    real_key = pane.key

    def key(k):
        if k == "Right":
            pane.checked.discard("2")    # something else on the seat unticked Banana just before Review
        return real_key(k)
    ok, info = G.menu_batch_submit("lab-seat", answers=ANSWER, armed=True, read_fn=pane.read, key_fn=key,
                                   type_fn=pane.type, settle_s=0)
    assert not ok and pane.submitted is None, info
    assert info["reason"] == "review_mismatch", info


def test_ticks_only_and_words_only_still_land():
    pane = ClaudeAUQ()
    ok, info = _replay(pane, [{"part": 0, "ns": ["3"]}])
    assert ok and pane.submitted == {"ns": ["3"], "text": None}, info
    pane = ClaudeAUQ()
    ok, info = _replay(pane, [{"part": 0, "ns": [], "text": "just words"}])
    assert ok and pane.submitted == {"ns": [], "text": "just words"}, info


def test_a_tick_already_on_screen_is_kept_not_pressed_again():
    pane = ClaudeAUQ()
    pane.checked = {"1"}
    ok, info = _replay(pane)
    assert ok and pane.submitted == {"ns": ["1", "2"], "text": "and a mango"}, info
    assert "1" not in pane.sent


def test_the_audit_line_says_whether_the_answer_was_delivered(monkeypatch, tmp_path):
    """gm (3): log the 200 body's outcome, not just ok."""
    import asyncio
    import json
    monkeypatch.setattr(G, "MENU_ANSWER_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    line = G._menu_submit_audit_line("s", "apr_1", ANSWER, True, None, True, {
        "durable": True, "delivered": False, "delivery": "toggle_not_landed",
        "replay": {"reason": "toggle_not_landed", "phase": "toggle0", "n": "1"}})
    assert line["delivered"] is False and line["delivery"] == "toggle_not_landed"
    assert line["replay_reason"] == "toggle_not_landed" and line["replay_phase"] == "toggle0"
    json.dumps(line)
    del asyncio
