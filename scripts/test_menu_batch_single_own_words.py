"""Own words on a SINGLE-choice part of a multi-part Claude menu are typed into that part, never into the composer.

The 12-17 defect (card apr_3a8b1616, three single-choice parts, own words on part 1 and picks on parts 2-3, answered
from the dashboard chat): the replay put the cursor on "Type something." and pressed Enter to "open the field", as
Claude Code did in August. On 2.1.284 the cursor on that row IS the field, and Enter on the EMPTY row declines the
whole AskUserQuestion: the seat got "User declined to answer questions" and the own words were then typed into its
composer, where they sat unsent.

The pane below is Claude Code 2.1.284's own screen, rendered as text and parsed by the REAL agent-status parser,
with every key applied the way that CLI applied it on a private lab seat (tmux -L lab, 2026-12-17): a digit answers
its part and moves on; with the cursor on the own-words row the footer adds "ctrl+g to edit in Vim" and typed text
lands in the row; Enter there answers the part with the words and moves on, or, with the row empty, declines the
menu; Right/Left change part; the review screen lists every answer; Enter on "1. Submit answers" submits.
"""
import importlib.util
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import watch_gateway as G
from approval_schema import ApprovalStore

_spec = importlib.util.spec_from_file_location("agent_status_for_single_words", os.path.join(_HERE, "agent-status.py"))
_AS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_AS)

RULE = "─" * 120
PARTS = [
    ("LAB map", "LAB mp test: which map plan?", [("1", "One map", "keep one"), ("2", "Two maps", "add one"),
                                                  ("3", "No map", "a visual")]),
    ("LAB head", "LAB mp test: which headline word?", [("1", "people", "keep"), ("2", "patients", "change"),
                                                        ("3", "both", "mix")]),
    ("LAB split", "LAB mp test: split the page?", [("1", "One page", "tighter"), ("2", "Two pages", "split")]),
]
WORDS = ("hold on, listen to the \"recording\" that should come through soon - it's 👍 and ❤️ from the call, "
         "the map should show decentralized trials, where to put a site, and how to find subjects; for biopharma "
         "sales it should show high-intent institutions compatible with the product. Thanks! 🚀 (that's all)")
SESSION = "lab-seat"


class SingleAUQ:
    """Three single-choice questions, as Claude Code 2.1.284 draws and drives them."""

    def __init__(self, hint=True, lose_typing=False):
        self.pi, self.cursor = 0, 1
        self.answers = {}                  # part -> label or own words
        self.field = {0: "", 1: "", 2: ""}  # own-words row text per part
        self.review = False
        self.declined = False
        self.submitted = None
        self.composer = ""
        self.hint = hint                   # False: a build whose footer never says the row holds the keys
        self.lose_typing = lose_typing     # True: tmux takes the text but the row never shows it
        self.sent = []

    def _ft(self):
        return len(PARTS[self.pi][2]) + 1

    def lines(self):
        if self.declined or self.submitted is not None:
            return ["● User declined to answer questions" if self.declined else "● picked", "", RULE,
                    f"❯ {self.composer}", RULE, "  ⏵⏵ bypass permissions on (shift+tab to cycle)"]
        tabs = "  ".join(f"{'☒' if i in self.answers else '☐'} {h}" for i, (h, _, _) in enumerate(PARTS))
        head = [RULE, f"←  {tabs}  ✔ Submit  →"]
        if self.review:
            body = ["Review your answers"]
            for i, (_, q, _) in enumerate(PARTS):
                body += [f" ● {q}", f"   → {self.answers[i]}"]
            return head + body + ["Ready to submit your answers?", "❯ 1. Submit answers", "  2. Cancel", "",
                                  "Enter to select · ↑/↓ to navigate · Esc to cancel"]
        _, q, opts = PARTS[self.pi]
        body = [q]
        for n, lab, det in opts:
            body += [f"{'❯' if self.cursor == int(n) else ' '} {n}. {lab}", f"     {det}"]
        ft = self._ft()
        body.append(f"{'❯' if self.cursor == ft else ' '} {ft}. {self.field[self.pi] or 'Type something.'}")
        body += [RULE, f"{'❯' if self.cursor == ft + 1 else ' '} {ft + 1}. Chat about this"]
        on_field = self.cursor == ft and self.hint
        body.append("Enter to select · Tab/Arrow keys to navigate · " + ("ctrl+g to edit in Vim · " if on_field else "")
                    + "Esc to cancel")
        return head + body

    def pane(self):
        return "\n".join(self.lines())

    def read(self):
        """The gateway reads the pane WITH its colours: the focused tab is drawn in reverse video, and that is the
        only thing on screen that says which part is up."""
        if self.declined or self.submitted is not None:
            return None
        plain = self.lines()
        focus = "Submit" if self.review else PARTS[self.pi][0]
        raw = [ln.replace(f" {focus}", f" \033[7m{focus}\033[27m", 1) if ln.startswith("←") else ln for ln in plain]
        return _AS.parse_pending_menu(plain, raw_lines=raw)

    def _answer(self, value):
        self.answers[self.pi] = value
        if self.pi == len(PARTS) - 1:
            self.review = True
        else:
            self.pi, self.cursor = self.pi + 1, 1

    def key(self, k):
        self.sent.append(k)
        if self.declined or self.submitted is not None:
            self.composer += {"Enter": "\n"}.get(k, k if len(k) == 1 else "")
            return True
        if self.review:
            if k == "Enter":
                self.submitted = dict(self.answers)
            elif k == "Left":
                self.review = False
                self.pi, self.cursor = len(PARTS) - 1, 1
            return True
        ft = self._ft()
        if self.cursor == ft and len(k) == 1:
            self.field[self.pi] += k            # the row holds the keys: a digit is text
        elif k.isdigit() and 1 <= int(k) < ft:
            self._answer(PARTS[self.pi][2][int(k) - 1][1])
        elif k == "Down":
            self.cursor = min(ft + 1, self.cursor + 1)
        elif k == "Up":
            self.cursor = max(1, self.cursor - 1)
        elif k == "Enter":
            if self.cursor == ft:
                if self.field[self.pi]:
                    self._answer(self.field[self.pi])
                else:
                    self.declined = True        # 2.1.284: Enter on the empty own-words row declines the menu
            elif self.cursor == ft + 1:
                self.declined = True            # "Chat about this"
            else:
                self._answer(PARTS[self.pi][2][self.cursor - 1][1])
        elif k == "Right":
            if self.pi == len(PARTS) - 1:
                self.review = True
            else:
                self.pi, self.cursor = self.pi + 1, 1
        elif k == "Left":
            self.pi, self.cursor = max(0, self.pi - 1), 1
        return True

    def type(self, text):
        self.sent.append(("type", text))
        if self.declined or self.submitted is not None:
            self.composer += text
        elif self.cursor == self._ft() and not self.lose_typing:
            self.field[self.pi] += text
        return True


def _replay(pane, answers):
    return G.menu_batch_submit(SESSION, answers=answers, armed=True, read_fn=pane.read, key_fn=pane.key,
                               type_fn=pane.type, pane_fn=pane.pane, settle_s=0,
                               expect_questions={i: q for i, (_, q, _) in enumerate(PARTS)})


def test_the_parser_reads_the_lab_screen():
    pane = SingleAUQ()
    menu = pane.read()
    assert menu["part_count"] == 3 and menu["part_index"] == 0 and not G._part_is_multi(menu)
    assert G._part_free_text_n(menu) == "4"
    pane.cursor = 4
    assert G._own_words_field_has_keys(pane.pane())
    pane.cursor = 1
    assert not G._own_words_field_has_keys(pane.pane())


def test_the_old_enter_first_declines_the_menu_on_this_screen():
    """The screen itself, without the replay: Enter on the empty row ends the menu and typing goes to the composer."""
    pane = SingleAUQ()
    for k in ("Down", "Down", "Down", "Enter"):
        pane.key(k)
    pane.type("hold on")
    assert pane.declined and pane.composer == "hold on"


@pytest.mark.parametrize("words_part", [0, 1, 2])
def test_own_words_on_any_part_land_in_that_part_and_submit(words_part):
    picks = {0: "2", 1: "2", 2: "2"}
    answers = [({"part": i, "ns": [], "text": WORDS} if i == words_part else {"part": i, "ns": [picks[i]]})
               for i in range(3)]
    pane = SingleAUQ()
    ok, info = _replay(pane, answers)
    assert ok and info.get("submitted"), info
    want = {i: (WORDS if i == words_part else PARTS[i][2][1][1]) for i in range(3)}
    assert pane.submitted == want
    assert not pane.declined and pane.composer == ""
    # No Enter on the own-words row before the words: the first key after the typing is the commit.
    t = pane.sent.index(("type", WORDS))
    assert "Enter" not in pane.sent[pane.sent.index("Down"):t]


def test_a_row_that_does_not_hold_the_keys_is_refused_before_anything_is_typed():
    pane = SingleAUQ(hint=False)
    ok, info = _replay(pane, [{"part": 0, "ns": [], "text": WORDS}, {"part": 1, "ns": ["2"]},
                              {"part": 2, "ns": ["2"]}])
    assert not ok and info["reason"] == "own_words_field_not_focused", info
    assert not any(isinstance(s, tuple) for s in pane.sent) and "Enter" not in pane.sent
    assert not pane.declined and pane.composer == "" and pane.read() is not None


def test_short_words_that_match_another_option_are_not_taken_as_typed():
    """"No" is inside "No map": the evidence is the own-words row itself, so lost typing never gets the Enter that
    would decline the menu."""
    pane = SingleAUQ(lose_typing=True)
    ok, info = _replay(pane, [{"part": 0, "ns": [], "text": "No"}, {"part": 1, "ns": ["2"]}, {"part": 2, "ns": ["2"]}])
    assert not ok and info["reason"] == "free_text_not_ingested", info
    assert "Enter" not in pane.sent and not pane.declined and pane.composer == ""


def test_a_line_break_in_the_words_goes_in_as_one_line():
    pane = SingleAUQ()
    ok, info = _replay(pane, [{"part": 0, "ns": ["2"]}, {"part": 1, "ns": [], "text": "first line\nsecond line"},
                              {"part": 2, "ns": ["2"]}])
    assert ok, info
    assert pane.submitted[1] == "first line second line" and pane.composer == ""


def test_a_one_question_menu_is_refused_before_any_key():
    menu = {"question": "Q?", "part_count": 1, "part_index": 0, "options": [
        {"n": "1", "label": "A"}, {"n": "2", "label": "Type something.", "input_kind": "free_text"}],
        "parts": [{"index": 0, "options": [{"n": "1", "label": "A"},
                                            {"n": "2", "label": "Type something.", "input_kind": "free_text"}]}]}
    sent = []
    ok, info = G._type_single_select_own_words(0, "2", WORDS, read_fn=lambda: menu, key_fn=sent.append,
                                               type_fn=sent.append, pane_fn=lambda: "", settle_s=0)
    assert not ok and info["reason"] == "single_part_own_words" and sent == [], info


def test_own_words_and_a_pick_on_one_single_choice_part_are_refused():
    pane = SingleAUQ()
    ok, info = _replay(pane, [{"part": 0, "ns": ["1"], "text": WORDS}, {"part": 1, "ns": ["2"]},
                              {"part": 2, "ns": ["2"]}])
    assert not ok and info["reason"] == "own_words_and_pick_on_single_select", info
    assert pane.sent == [] and pane.read() is not None


MENU = {"question": PARTS[0][1], "walk_complete": True, "part_count": 3,
        "parts": [{"index": i, "question": q, "select": "single", "tab_label": h,
                   "options": [{"n": n, "label": lab} for n, lab, _ in opts]
                   + [{"n": str(len(opts) + 1), "label": "Type something.", "input_kind": "free_text"}]}
                  for i, (h, q, opts) in enumerate(PARTS)]}


@pytest.fixture
def store(tmp_path):
    s = ApprovalStore(db_path=str(tmp_path / "t.db"))
    s.migrate()
    s.create(from_agent=SESSION, question=PARTS[0][1], worker_kind="pane", kind="menu",
             menu=MENU, op_key=f"menu:{SESSION}:sample", options=["One map", "Two maps", "No map"])
    return s


def _durable(store, pane, menu_open, answers=None):
    fallback = []
    replay = lambda session, *, answers, armed, **kw: G.menu_batch_submit(
        session, answers=answers, armed=armed, read_fn=pane.read, key_fn=pane.key, type_fn=pane.type,
        pane_fn=pane.pane, settle_s=0, **kw)
    answers = answers or [{"part": 0, "ns": [], "text": WORDS}, {"part": 1, "ns": ["2"]}, {"part": 2, "ns": ["2"]}]
    ok, info = G.durable_first_batch_submit(SESSION, answers, store=store, armed=True, submit_fn=replay,
                                            resume_fn=lambda row, a: fallback.append(a),
                                            menu_open_fn=lambda: menu_open)
    return ok, info, fallback


def test_a_refused_replay_with_the_menu_up_waits_again_in_plain_words(store):
    pane = SingleAUQ(hint=False)
    ok, info, fallback = _durable(store, pane, menu_open=True)
    row = store.get(info["id"])
    assert ok and info["not_sent"] == G.BATCH_NOT_SENT and fallback == [], info
    assert row["status"] == "pending" and row["resume_error"] == G.BATCH_NOT_SENT
    assert pane.composer == "" and not pane.declined


def test_a_refused_replay_whose_menu_left_keeps_the_durable_delivery(store):
    pane = SingleAUQ(hint=False)
    ok, info, fallback = _durable(store, pane, menu_open=False)
    assert ok and "not_sent" not in info and len(fallback) == 1, info
    assert store.get(info["id"])["status"] == "answered"


def test_a_refusal_after_a_part_was_answered_keeps_the_durable_delivery(store):
    """Part 1's words went in and moved the menu on; part 2 is then refused (no own-words row on that screen). The
    menu is half answered, so a re-tap could never replay it: the card is not sent back, the durable path runs."""
    pane = SingleAUQ()
    real_read = pane.read

    def read():
        m = real_read()
        if isinstance(m, dict) and pane.pi == 1:      # part 2 drawn without its own-words row
            m = {**m, "options": [o for o in m["options"] if o.get("n") != "4"],
                 "parts": [{**m["parts"][0], "options": [o for o in m["parts"][0]["options"] if o.get("n") != "4"]}]}
        return m
    pane.read = read
    answers = [{"part": 0, "ns": [], "text": WORDS}, {"part": 1, "ns": [], "text": "patients please"},
               {"part": 2, "ns": ["2"]}]
    ok, info, fallback = _durable(store, pane, menu_open=True, answers=answers)
    assert ok and "not_sent" not in info and len(fallback) == 1, info
    assert info["replay"]["answer_keys"] > 0 and store.get(info["id"])["status"] == "answered"


def test_the_default_menu_check_needs_the_cards_own_menu(monkeypatch):
    row = {"menu": MENU}
    monkeypatch.setattr(G, "_current_menu", lambda s: {"question": "Something else the agent asked?"})
    assert G._anchor_menu_up(SESSION, row) is False
    monkeypatch.setattr(G, "_current_menu", lambda s: {"question": PARTS[1][1]})
    assert G._anchor_menu_up(SESSION, row) is True
    monkeypatch.setattr(G, "_current_menu", lambda s: None)
    assert G._anchor_menu_up(SESSION, row) is False


def test_a_delivered_replay_resumes_the_card(store):
    pane = SingleAUQ()
    ok, info, fallback = _durable(store, pane, menu_open=True)
    assert ok and info["delivered"] and fallback == [], info
    assert store.get(info["id"])["status"] == "resumed"
    assert pane.submitted[0] == WORDS


class _Req:
    def __init__(self, actor):
        self.headers = {"X-Actor": actor} if actor else {}


@pytest.mark.parametrize("actor,device,web", [
    ("operator:web:someone", None, True), ("operator:web", None, True), ("operator:web", "abc:iPhone", False),
    ("interactive:some-seat", None, False), (None, None, False), ("operator:watch", None, False),
])
def test_the_dashboard_api_answer_is_stamped_web(actor, device, web):
    assert G._web_actor(_Req(actor), device) is web
