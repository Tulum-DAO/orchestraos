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

    WIDTH = 160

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
                picked.append(f'"{self.text}"' if "," in self.text else self.text)
            return head + ["Review your answers", "", f" ● {QUESTION}"] + self._wrap("   → ", ", ".join(picked)) + ["",
                           "Ready to submit your answers?", "", "❯ 1. Submit answers", "  2. Cancel", "",
                           "Enter to select · ↑/↓ to navigate · Esc to cancel"]
        body = [QUESTION, ""]
        for n, lab, det in OPTIONS:
            body += self._row(n, lab, det)
        body += self._row("4", self.text or "Type something")
        body += ["     Submit", RULE, "  5. Chat about this", "", "Enter to select · ↑/↓ to navigate · Esc to cancel"]
        return head + body

    def _wrap(self, lead, text):
        """2.1.284 wraps a long review line at a word, continuation indented under the text (no "…")."""
        out, cur = [], lead
        for w in text.split(" "):
            if len(cur) + len(w) + 1 > self.WIDTH and cur.strip() not in ("→", ""):
                out.append(cur.rstrip())
                cur = "   "
            cur += ("" if cur.endswith(" ") else " ") + w
        return out + [cur.rstrip()]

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


LONG = ("and a mango, then a very long note so the review line has to wrap or be cut: lorem ipsum dolor sit amet "
        "consectetur adipiscing elit sed do eiusmod tempor incididunt ut labore et dolore magna aliqua end")


def test_long_own_words_with_a_comma_wrap_on_review_and_still_submit():
    """r1 B1, the shape captured on 2.1.284: quoted (it has a comma) and wrapped onto a second line, no "…"."""
    pane = ClaudeAUQ()
    ok, info = _replay(pane, [{"part": 0, "ns": ["1", "2"], "text": LONG}])
    assert ok and pane.submitted == {"ns": ["1", "2"], "text": LONG}, info


def test_the_real_2_1_284_review_screens_parse_to_the_answer():
    """The captured screens themselves (fixtures/claude-2.1.284), through the real parser."""
    fx = os.path.join(_HERE, "fixtures", "claude-2.1.284")
    short = _AS.parse_pending_menu(open(os.path.join(fx, "auq_review.pane.txt")).read().splitlines())
    assert G._review_mismatch(short, {0: {"question": QUESTION, "labels": ["Apple", "Banana"],
                                          "text": "and a mango"}}) is None
    long_ = _AS.parse_pending_menu(open(os.path.join(fx, "auq_review_long.pane.txt")).read().splitlines())
    text = open(os.path.join(fx, "auq_review_long.text")).read().strip()
    assert G._review_mismatch(long_, {0: {"question": QUESTION, "labels": ["Apple", "Banana"],
                                          "text": text}}) is None
    assert G._review_mismatch(long_, {0: {"question": QUESTION, "labels": ["Apple"], "text": text}}) is not None
    menu = _AS.parse_pending_menu(open(os.path.join(fx, "auq_multi_select.pane.txt")).read().splitlines())
    assert G._part_is_multi(menu) and G._part_free_text_n(menu) == "4"


@pytest.mark.parametrize("line,items,ok", [
    ("Apple, Banana, and a mango", ["Apple", "Banana", "and a mango"], True),
    ("Banana, Apple", ["Apple", "Banana"], True),                                   # order is not identity
    ('Apple, "mango, and kiwi"', ["Apple", "mango, and kiwi"], True),              # a quoted item keeps its comma
    ("Apple, Banana", ["Apple"], False),
    ("Apple", ["Apple", "Banana"], False),
    ("Apple, Banana, and a man…", ["Apple", "Banana", "and a mango"], True),       # a cut line starts the answer
    ("Apple, Cherry, and a man…", ["Apple", "Banana", "and a mango"], False),
    ('Apple, "he said \\"hi\\" twice"', ["Apple", 'he said "hi" twice'], True),       # r2 B1: a quote in the words
    ('Apple, he said "hi"', ["Apple", 'he said "hi"'], True),
    ("Red, white, Blue", ["Red, white", "Blue"], True),                              # r2 S2: a comma in a label
    ("blue, but darker", ["blue, but darker"], True),                                # single-select words, unquoted
    ("Apple, Banana", ["Apple", "Banana", "Cherry"], False),
    ("Apple, Banana, Cherry", ["Apple", "Banana"], False),
])
def test_the_review_line_rules(line, items, ok):
    assert G._review_line_matches(line, items) is ok


def test_an_unwanted_tick_already_on_screen_is_removed_and_checked():
    pane = ClaudeAUQ()
    pane.checked = {"3"}
    ok, info = _replay(pane)
    assert ok and pane.submitted == {"ns": ["1", "2"], "text": "and a mango"}, info
    assert pane.sent.count("3") == 1


def test_a_tick_lost_while_the_words_go_in_stops_before_review():
    """The whole-part check: a box that changed during the own-words step is caught before Right."""
    pane = ClaudeAUQ()
    real = pane.key

    def key(k):
        if k == "Up" and pane.editing:
            pane.checked.discard("1")
        return real(k)
    ok, info = G.menu_batch_submit("lab-seat", answers=ANSWER, armed=True, read_fn=pane.read, key_fn=key,
                                   type_fn=pane.type, settle_s=0)
    assert not ok and info["reason"] == "answer_not_on_screen" and "Right" not in pane.sent, info


def test_own_words_lost_on_commit_stop_before_review():
    pane = ClaudeAUQ()
    real = pane.key
    calls = {"n": 0}

    def key(k):
        r = real(k)
        if k == "Up":
            calls["n"] += 1
            pane.checked.discard("4")      # the own-words row unticked after its close proof was read
        return r
    real_read = pane.read
    reads = {"n": 0}

    def read():
        reads["n"] += 1
        return real_read()
    ok, info = G.menu_batch_submit("lab-seat", answers=ANSWER, armed=True, read_fn=read, key_fn=key,
                                   type_fn=pane.type, settle_s=0)
    assert not ok and pane.submitted is None and "Right" not in pane.sent, info


def test_own_words_asked_for_but_the_row_already_filled_is_refused_before_any_key():
    """r1 L1: a filled own-words row is not recognised as one; it must not read as an unwanted tick."""
    pane = ClaudeAUQ()
    pane.checked, pane.text = {"4"}, "words typed at the terminal"
    ok, info = _replay(pane)
    assert not ok and info["reason"] == "no_free_text_option" and pane.sent == [], info


def test_the_notice_says_the_menu_is_still_open_when_the_replay_stopped_on_it():
    """r1 S1: "the live menu had already closed" only when it had."""
    import json
    from approval_schema import ApprovalStore
    import tempfile
    d = tempfile.mkdtemp()
    st = ApprovalStore(db_path=os.path.join(d, "t.db")); st.migrate()
    menu = {"question": QUESTION, "part_count": 1, "walk_complete": True,
            "parts": [{"index": 0, "question": QUESTION, "select": "multi",
                       "options": [{"n": "1", "label": "Apple"}, {"n": "2", "label": "Banana"},
                                   {"n": "3", "label": "Cherry"}, {"n": "4", "label": "Type something"}]}]}
    st.create(from_agent="lab-seat", question=QUESTION, worker_kind="pane", kind="menu", menu=menu,
              op_key="menu:lab-seat:x", options=["Apple", "Banana", "Cherry"])
    for reason, closed in (("toggle_not_landed", False), ("menu_gone", True)):
        st2 = ApprovalStore(db_path=os.path.join(d, f"{reason}.db")); st2.migrate()
        st2.create(from_agent="lab-seat", question=QUESTION, worker_kind="pane", kind="menu", menu=menu,
                   op_key="menu:lab-seat:x", options=["Apple", "Banana", "Cherry"])
        ok, info = G.durable_first_batch_submit("lab-seat", ANSWER, store=st2, armed=True,
                                                submit_fn=lambda s, **kw: (False, {"reason": reason}),
                                                resume_fn=lambda row, a: None)
        assert ok and info["delivered"] is False and info["delivery"] == reason, info
        assert ("already closed" in info["notice"]) is closed, info["notice"]
        assert closed or reason in info["notice"]
    json.dumps(info)


class TwoPart:
    """r1 S3: a single-select part (a digit answers it and moves on) then a multi-select part with own words, as
    2.1.284 drove it on 2026-12-02 (real run: "Green" / "Apple, Cherry, and a kiwi" in 9.5 s)."""

    def __init__(self, drop=()):
        self.pi, self.colour, self.ticks, self.text = 0, None, set(), ""
        self.cursor, self.editing, self.submitted, self.drop, self.sent = 1, False, None, list(drop), []

    def _review(self):
        f = [lab for n, lab in (("1", "Apple"), ("2", "Banana"), ("3", "Cherry")) if n in self.ticks]
        if "4" in self.ticks and self.text:
            f.append(self.text)
        ctx = "Review your answers\n● Q colour?\n→ " + {"1": "Blue", "2": "Green"}.get(self.colour, "") + \
              "\n● Q fruits?\n→ " + ", ".join(f)
        opts = [{"n": "1", "label": "Submit answers"}, {"n": "2", "label": "Cancel"}]
        return {"question": "Ready to submit your answers?", "options": opts, "context": ctx, "part_index": 2,
                "part_count": 2, "tabs": ["Colour", "Fruits", "Submit"], "submit_tab_index": 2,
                "tab_state": [{"label": "Colour", "answered": self.colour is not None},
                              {"label": "Fruits", "answered": bool(self.ticks)}]}

    def read(self):
        if self.submitted is not None:
            return None
        base = {"part_count": 2, "tabs": ["Colour", "Fruits", "Submit"], "submit_tab_index": 2}
        if self.pi >= 2:
            return self._review()
        if self.pi == 0:
            opts = [{"n": "1", "label": "Blue"}, {"n": "2", "label": "Green"}, {"n": "3", "label": "Type something."}]
            return {**base, "question": "Q colour?", "part_index": 0, "selected_n": str(self.cursor),
                    "parts": [{"index": 0, "question": "Q colour?", "select": "single", "options": opts}],
                    "options": opts}
        opts = [{"n": "1", "label": "Apple", "checked": "1" in self.ticks},
                {"n": "2", "label": "Banana", "checked": "2" in self.ticks},
                {"n": "3", "label": "Cherry", "checked": "3" in self.ticks},
                {"n": "4", "label": self.text or "Type something", "checked": "4" in self.ticks}]
        return {**base, "question": "Q fruits?", "part_index": 1, "selected_n": str(self.cursor), "checkbox": True,
                "parts": [{"index": 1, "question": "Q fruits?", "select": "multi", "options": opts}], "options": opts}

    def key(self, k):
        self.sent.append(k)
        if k in self.drop:
            self.drop.remove(k)
            return True
        if self.editing:
            if k in ("Up", "Down"):
                self.editing, self.cursor = False, self.cursor + (-1 if k == "Up" else 1)
            return True
        if self.pi >= 2:
            if k == "Enter":
                self.submitted = (self.colour, sorted(self.ticks - {"4"}), self.text or None)
            elif k == "Left":
                self.pi = 1
        elif k == "Right":
            self.pi, self.cursor = self.pi + 1, 1
        elif k == "Left":
            self.pi, self.cursor = max(0, self.pi - 1), 1
        elif self.pi == 0 and k in ("1", "2"):
            self.colour, self.pi, self.cursor = k, 1, 1          # single-select: answers and moves on
        elif self.pi == 1 and k in ("1", "2", "3"):
            self.ticks ^= {k}
        elif k == "Down":
            self.cursor = min(4, self.cursor + 1)
        elif k == "Up":
            self.cursor = max(1, self.cursor - 1)
        elif k == "Enter" and self.pi == 1 and self.cursor == 4:
            self.ticks.add("4")
            self.editing = True
        return True

    def type(self, t):
        self.sent.append(("type", t))
        if self.editing:
            self.text += t
        return True


TWO = [{"part": 0, "ns": ["2"]}, {"part": 1, "ns": ["1", "3"], "text": "and a kiwi"}]


def _two(pane):
    return G.menu_batch_submit("lab-seat", answers=TWO, armed=True, read_fn=pane.read, key_fn=pane.key,
                               type_fn=pane.type, settle_s=0, expect_questions={0: "Q colour?", 1: "Q fruits?"})


def test_a_single_then_multi_menu_lands_whole():
    pane = TwoPart()
    ok, info = _two(pane)
    assert ok and pane.submitted == ("2", ["1", "3"], "and a kiwi"), info


def test_a_lost_tick_on_the_multi_part_of_a_two_part_menu_submits_nothing():
    pane = TwoPart(drop=("3",))
    ok, info = _two(pane)
    assert not ok and pane.submitted is None and info["reason"] == "toggle_not_landed" and info["part"] == 1, info


def test_two_questions_where_one_contains_the_other_are_matched_by_position():
    """r2 S1: "Which fruits?" and "Which fruits? (pick one)"; the second part is checked against its own line."""
    menu = {"part_count": 2, "context": "Review your answers\n● Which fruits?\n→ Apple\n"
                                        "● Which fruits? (pick one)\n→ Banana"}
    exp = {0: {"question": "Which fruits?", "labels": ["Apple"]},
           1: {"question": "Which fruits? (pick one)", "labels": ["Banana"]}}
    assert G._review_mismatch(menu, exp) is None
    exp[1]["labels"] = ["Apple"]
    assert G._review_mismatch(menu, exp)["part"] == 1


def test_an_empty_expected_question_never_matches_another_part():
    """r1 L3, pinned (r2 L1)."""
    menu = {"part_count": 2, "context": "Review your answers\n● Q one?\n→ Apple\n● Q two?\n→ Banana"}
    assert G._review_mismatch(menu, {1: {"question": "", "labels": ["Cherry"]}}) is None
