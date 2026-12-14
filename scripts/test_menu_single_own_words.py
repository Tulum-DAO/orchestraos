"""A single-choice part answered in the person's own words lands, and a failed replay never types into the composer.

12-14 (gm msg_a4b5df12): Shaw answered a 2-part AskUserQuestion from the chat with his own words on part 0 and an
option on part 1. The replay used the multi-select sequence (cursor onto "Type something.", Enter to open, type):
on a SINGLE-choice part Claude Code 2.1.284 treats Enter on the empty own-words row as cancel ("User declined to
answer questions"), so the menu closed, the replay then typed his words into the seat's composer, and the
fallback delivery was refused as "busy" for ten minutes.

The pane below is that CLI's screen for that menu (captured on a private lab seat, 2026-12-14), parsed by the REAL
agent-status parser with the ANSI tab highlight it reads the current part from. Keys act as they did there: on a
single-choice part the focused own-words row is the field (typed text lands in it), Enter with words answers the
part and moves on, Enter on the empty row cancels the menu, a digit answers + moves on, and the review screen
lists each answer.
"""
import importlib.util
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import watch_gateway as G

_spec = importlib.util.spec_from_file_location("agent_status_single_ow", os.path.join(_HERE, "agent-status.py"))
_AS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_AS)

RULE = "─" * 80
HL_ON, HL_OFF = "\x1b[38;5;16m\x1b[48;5;153m", "\x1b[39m\x1b[49m"
PARTS = [("Use cases", "Which use cases should I add to the page?",
          [("1", "All 5 recommended", "Five cases"), ("2", "The 5 + Senior Care", "Six cases"),
           ("3", "Just the top 3", "Three cases")]),
         ("Format", "How should the new section be laid out?",
          [("1", "Card grid", "Grid"), ("2", "Tabbed strip", "Tabs")])]


class SingleChoiceAUQ:
    """Two single-choice questions, as Claude Code 2.1.284 draws and drives them."""

    def __init__(self):
        self.part = 0
        self.cursor = 1
        self.texts = {0: "", 1: ""}
        self.answers = {}
        self.review = False
        self.closed = None              # "declined" | "submitted"
        self.composer = ""              # where typing lands once the menu is gone
        self.sent = []

    def _tabs(self):
        cells = []
        for i, (tab, _, _) in enumerate(PARTS):
            mark = "☒" if i in self.answers else "☐"
            cell = f" {mark} {tab} "
            cells.append(f"{HL_ON}{cell}{HL_OFF}" if (i == self.part and not self.review) else cell)
        sub = f"{HL_ON} ✔ Submit {HL_OFF}" if self.review else " ✔ Submit "
        return "← " + "".join(cells) + sub + " →"

    def raw_lines(self):
        head = [RULE, self._tabs(), ""]
        if self.review:
            body = ["Review your answers", ""]
            for i, (_, q, opts) in enumerate(PARTS):
                a = self.answers.get(i)
                label = dict((n, lab) for n, lab, _ in opts).get(a, a)
                body += [f" ● {q}", f"   → {label}"]
            return head + body + ["", "Ready to submit your answers?", "", "❯ 1. Submit answers", "  2. Cancel", "",
                                  "Enter to select · ↑/↓ to navigate · Esc to cancel"]
        _, q, opts = PARTS[self.part]
        ft, chat = str(len(opts) + 1), str(len(opts) + 2)
        body = [q, ""]
        for n, lab, det in opts:
            body += [f"{'❯' if self.cursor == int(n) else ' '} {n}. {lab}", f"     {det}"]
        body += [f"{'❯' if self.cursor == int(ft) else ' '} {ft}. {self.texts[self.part] or 'Type something.'}",
                 RULE, f"  {chat}. Chat about this", "",
                 "Enter to select · Tab/Arrow keys to navigate · Esc to cancel"]
        return head + body

    def read(self):
        if self.closed:
            return None
        raw = self.raw_lines()
        return _AS.parse_pending_menu([_AS.strip_ansi(l) for l in raw], raw_lines=raw)

    def _advance(self):
        self.cursor = 1
        if self.part + 1 < len(PARTS):
            self.part += 1
        else:
            self.review = True

    def key(self, k):
        self.sent.append(k)
        if self.closed:
            self.composer += "" if k in ("Enter", "Up", "Down", "Left", "Right", "Escape") else k
            return True
        if self.review:
            if k == "Enter":
                self.closed = "submitted"
            elif k == "Left":
                self.review, self.part = False, len(PARTS) - 1
            return True
        n_opts = len(PARTS[self.part][2])
        ft = n_opts + 1
        if k == "Escape":
            self.closed = "declined"
        elif k == "Down":
            self.cursor = min(ft + 1, self.cursor + 1)
        elif k == "Up":
            self.cursor = max(1, self.cursor - 1)
        elif k == "Right":
            self._advance() if self.part + 1 < len(PARTS) or self.answers else None
        elif k == "Left":
            self.part, self.cursor = max(0, self.part - 1), 1
        elif k == "Enter":
            if self.cursor == ft:
                if not self.texts[self.part]:
                    self.closed = "declined"          # Enter on the EMPTY own-words row cancels the menu
                    return True
                self.answers[self.part] = self.texts[self.part]
            elif self.cursor <= n_opts:
                self.answers[self.part] = str(self.cursor)
            self._advance()
        elif k.isdigit() and 1 <= int(k) <= n_opts:
            self.answers[self.part] = k
            self._advance()
        return True

    def type(self, text):
        self.sent.append(("type", text))
        if self.closed:
            self.composer += text                    # the menu is gone: typing lands in the agent's composer
        elif not self.review and self.cursor == len(PARTS[self.part][2]) + 1:
            self.texts[self.part] += text
        return True


WORDS = "I’m specifically referring to different use cases of clinical trials"
SHAW = [{"part": 0, "ns": [], "text": WORDS}, {"part": 1, "ns": ["2"]}]
EQ = {0: PARTS[0][1], 1: PARTS[1][1]}


def _replay(pane, answers=SHAW):
    return G.menu_batch_submit("lab-seat", answers=answers, armed=True, read_fn=pane.read, key_fn=pane.key,
                               type_fn=pane.type, settle_s=0, expect_questions=EQ)


def test_the_parser_reads_this_pane_as_the_live_gateway_does():
    pane = SingleChoiceAUQ()
    m = pane.read()
    assert m["part_index"] == 0 and m["multipart"] and m["question"] == PARTS[0][1]
    pane.key("1")
    assert pane.read()["part_index"] == 1


def test_shaws_answer_lands_whole():
    pane = SingleChoiceAUQ()
    ok, info = _replay(pane)
    assert ok is True, (info, pane.sent)
    assert pane.closed == "submitted" and pane.answers == {0: WORDS, 1: "2"}
    assert pane.composer == ""


def test_a_menu_that_closes_mid_replay_never_gets_words_in_the_composer(monkeypatch):
    """If anything closes the menu before the words are typed, nothing is typed anywhere."""
    pane = SingleChoiceAUQ()
    real_key = pane.key

    def key(k):
        real_key(k)
        if k == "Down" and pane.cursor == 4:
            pane.closed = "declined"                  # the person pressed Esc at the terminal, say
        return True
    pane.key = key
    ok, info = _replay(pane)
    assert ok is False and info["reason"] == "menu_gone" and pane.composer == ""


def test_words_that_did_not_land_are_never_entered():
    """Enter on a row the words did not reach would submit it empty, which cancels the menu."""
    pane = SingleChoiceAUQ()
    pane.type = lambda text: pane.sent.append(("type", text)) or True     # tmux took it, the row did not
    ok, info = _replay(pane)
    assert ok is False and info["reason"] == "free_text_not_ingested" and pane.closed is None
    assert "Enter" not in pane.sent


def test_options_only_still_land():
    pane = SingleChoiceAUQ()
    ok, info = _replay(pane, [{"part": 0, "ns": ["3"]}, {"part": 1, "ns": ["1"]}])
    assert ok is True and pane.answers == {0: "3", 1: "1"} and pane.closed == "submitted", (info, pane.sent)


def test_multi_select_never_types_after_its_open_key_closed_the_menu():
    """The multi path presses Enter to open the own-words field. If that Enter closed the menu instead (a CLI that
    reads it as cancel, as 2.1.284 does on a single-choice part), the words must not be typed into the composer."""
    from test_menu_batch_deterministic import ClaudeAUQ
    pane = ClaudeAUQ()
    real_key = pane.key

    def key(k):
        if k == "Enter" and pane.cursor == 4 and not pane.review:
            pane.sent.append(k)
            pane.submitted = {"declined": True}       # read() -> None from here on
            return True
        return real_key(k)
    pane.key = key
    ok, info = G.menu_batch_submit("lab-seat", answers=[{"part": 0, "ns": ["1"], "text": "and a mango"}],
                                   armed=True, read_fn=pane.read, key_fn=pane.key, type_fn=pane.type, settle_s=0)
    assert ok is False and info["reason"] == "menu_gone"
    assert not any(isinstance(s, tuple) and s[0] == "type" for s in pane.sent), pane.sent


# ---- an answer recorded but not delivered live is never silent (gm msg_c49ae8c5) ----

class _Row(dict):
    pass


class _St:
    def __init__(self):
        self.row = {"id": "apr_x", "kind": "menu", "status": "pending", "from_agent": "seat-a",
                    "menu": __import__("json").dumps({"walk_complete": True, "part_count": 2, "parts": [
                        {"index": 0, "question": PARTS[0][1], "select": "single",
                         "options": [{"n": "1", "label": "A"}, {"n": "2", "label": "Type something."}]},
                        {"index": 1, "question": PARTS[1][1], "select": "single",
                         "options": [{"n": "1", "label": "Card grid"}, {"n": "2", "label": "Tabbed strip"}]}]})}
        self.acked = []

    def pending_menu_row_for_session(self, s):
        return self.row

    def latest_menu_row_for_session(self, s):
        return None

    def record_batch_answer(self, rid, answers, **kw):
        self.row = {**self.row, "status": "answered"}
        return True

    def get(self, rid):
        return self.row

    def ack(self, rid):
        self.acked.append(rid)

    def resolve_pending_menus_for_session(self, s):
        return 0


ANS = [{"part": 0, "ns": [], "text": "words"}, {"part": 1, "ns": ["2"]}]


def test_an_undelivered_answer_alarms_gm_once_with_the_fallbacks_outcome():
    alarms = []
    ok, info = G.durable_first_batch_submit(
        "seat-a", ANS, store=_St(), armed=True, expect_row_id="apr_x",
        submit_fn=lambda *a, **k: (False, {"reason": "menu_gone", "phase": "freetext0"}),
        resume_fn=lambda row, ans: {"injected": False, "reason": "busy", "session": "seat-a"},
        alarm_fn=lambda *a: alarms.append(a))
    assert ok is True and info["delivered"] is False
    assert len(alarms) == 1
    session, row, replay, outcome = alarms[0]
    assert session == "seat-a" and row["id"] == "apr_x" and replay["phase"] == "freetext0"
    assert outcome["reason"] == "busy"


def test_a_delivered_answer_alarms_nobody():
    alarms = []
    ok, info = G.durable_first_batch_submit(
        "seat-a", ANS, store=_St(), armed=True, expect_row_id="apr_x",
        submit_fn=lambda *a, **k: (True, {"submitted": True}), resume_fn=lambda *a: None,
        alarm_fn=lambda *a: alarms.append(a))
    assert ok is True and info["delivered"] is True and alarms == []


def test_the_default_alarm_mails_gm_what_happened(monkeypatch):
    sent = []

    class FakeStore:
        def send(self, **kw):
            sent.append(kw)
    monkeypatch.setitem(sys.modules, "msg_store", type(sys)("msg_store"))
    sys.modules["msg_store"].MessageStore = FakeStore
    G._report_undelivered_answer("seat-a", {"id": "apr_x", "from_agent": "seat-a"},
                                 {"reason": "menu_gone", "phase": "freetext0"},
                                 {"injected": False, "reason": "busy"})
    assert len(sent) == 1 and sent[0]["to_agent"] == "gm" and sent[0]["priority"] == "high"
    assert "apr_x" in sent[0]["subject"] and "seat-a" in sent[0]["subject"]
    assert "menu_gone" in sent[0]["body"] and "freetext0" in sent[0]["body"] and "busy" in sent[0]["body"]


def test_an_alarm_that_cannot_send_never_breaks_the_submit():
    ok, info = G.durable_first_batch_submit(
        "seat-a", ANS, store=_St(), armed=True, expect_row_id="apr_x",
        submit_fn=lambda *a, **k: (False, {"reason": "menu_gone"}), resume_fn=lambda *a: {},
        alarm_fn=lambda *a: 1 / 0)
    assert ok is True and info["delivered"] is False


def test_words_that_match_another_option_are_checked_on_the_own_words_row_only():
    """Review r2: the ingest check matched the words against EVERY option, so words like "All 5" were "present" in
    "All 5 recommended" even when the typing never reached the own-words row; Enter then hit the empty row and
    cancelled the menu."""
    pane = SingleChoiceAUQ()
    pane.type = lambda text: pane.sent.append(("type", text)) or True     # tmux took it, the row did not
    ok, info = _replay(pane, [{"part": 0, "ns": [], "text": "All 5"}, {"part": 1, "ns": ["2"]}])
    assert ok is False and info["reason"] == "free_text_not_ingested" and pane.closed is None
    assert "Enter" not in pane.sent


@pytest.mark.parametrize("outcome, says", [
    ({"injected": False, "reason": "menu_open"}, "nothing was written"),
    ({"injected": False, "reason": "busy"}, "durable mail to the seat was written"),
    ({"injected": True, "reason": "delivered"}, "fallback delivered it"),
])
def test_the_alarm_says_what_the_fallback_actually_did(monkeypatch, outcome, says):
    sent = []

    class FakeStore:
        def send(self, **kw):
            sent.append(kw)
    monkeypatch.setitem(sys.modules, "msg_store", type(sys)("msg_store"))
    sys.modules["msg_store"].MessageStore = FakeStore
    G._report_undelivered_answer("seat-a", {"id": "apr_x", "from_agent": "seat-a"}, {"reason": "menu_gone"}, outcome)
    assert says in sent[0]["body"]
