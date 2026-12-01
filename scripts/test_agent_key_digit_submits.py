"""A digit pick from the dashboard SUBMITS a Claude Code AskUserQuestion menu.

Since Claude Code 2.1.260 a single-select AskUserQuestion reads "Enter to select": a digit only moves the highlight,
and the question stays open until Enter. /agent-key sent the digit alone ("Claude Code menus commit on digit", true
for permission prompts) and answered 200, so the operator's pick highlighted option 1 twice, the dashboard showed
"Chose: 1" twice, and the agent sat waiting (pm-intentmagic, gm msg_28647aec). Now: the digit, then a re-read; the
same question still up -> Enter, and 200 only once the question is gone; still up after that -> 502
unverified_submit, nothing recorded. A menu the digit itself ended (a permission prompt), or replaced (the next
question of a multi-question ask), gets no Enter. The menu here is the detector's parse of the real 2.1.260 capture.
"""
import asyncio
import importlib.util
import json
import os

import pytest

import scripts.watch_gateway as G

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("agent_status_mod", os.path.join(_HERE, "agent-status.py"))
A = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(A)

SESSION = "seat"
UA = "Mozilla/5.0 dashboard"


def _menu_from_capture():
    raw = open(os.path.join(_HERE, "fixtures", "chrome-2.1.260", "decision_menu.pane.txt")).read()
    lines = raw.split("\n")
    menu = A.parse_pending_menu([l.rstrip() for l in lines], has_composer_box=False, raw_lines=lines)
    assert menu and menu.get("question"), "the real 2.1.260 capture must parse to a menu"
    return menu


ASK = _menu_from_capture()
NEXT_Q = {**ASK, "question": "And the second question?"}
PERMISSION = {"kind": "permission", "question": "Do you want to proceed? [Bash]", "context": "Bash command\nls",
              "options": [{"n": "1", "label": "Yes"}, {"n": "2", "label": "No"}]}


class _Req:
    def __init__(self, payload):
        self.headers = {"Authorization": "Bearer fleet-tok", "User-Agent": UA}
        self._payload = payload
        self.query = {}
        self.match_info = {}

    async def json(self):
        return self._payload


@pytest.fixture
def pane(monkeypatch, tmp_path):
    """A pane whose menu reacts to keys: `commit` says what ends it ("enter": a digit only highlights, as the
    2.1.260 AskUserQuestion; "digit": the digit ends it, as a permission prompt; "next": digit+Enter brings the
    next question; "never": nothing ends it)."""
    state = {"menu": ASK, "commit": "enter", "sent": [], "digit": False}

    class _AS:
        def get_agent_status(self, session):
            return {"pending_menu": state["menu"], "state": "waiting"}

    class _R:
        returncode = 0

    def tmux(*a):
        state["sent"].append(a)
        keys = a[3:] if a[:1] == ("send-keys",) else ()
        for k in keys:
            if k.isdigit():
                state["digit"] = True
                if state["commit"] == "digit":
                    state["menu"] = None
            elif k == "Enter" and state["digit"]:
                if state["commit"] == "enter":
                    state["menu"] = None
                elif state["commit"] == "next":
                    state["menu"] = NEXT_Q
        return _R()

    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    monkeypatch.setenv("PANE_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setenv("MENU_ANSWER_LOG", str(tmp_path / "menu-answers.jsonl"))
    monkeypatch.setattr(G, "gateway_token", lambda: "fleet-tok")
    monkeypatch.setattr(G, "_PERM_INSTANCE_LEDGER", str(tmp_path / "ledger.json"), raising=False)
    monkeypatch.setattr(G, "_agent_status", lambda: _AS())
    monkeypatch.setattr(G, "_tmux_session_names", lambda: [SESSION])
    monkeypatch.setattr(G, "_is_gemini_session", lambda s: False)
    monkeypatch.setattr(G, "_protected_refusal", lambda request, session: None)
    monkeypatch.setattr(G, "_SERVED", G._OrderedDict())
    monkeypatch.setattr(G, "_tmux", tmux)
    monkeypatch.setattr(G, "AGENT_KEY_DIGIT_SETTLE_S", 0, raising=False)
    monkeypatch.setattr(G, "MENU_COMMIT_VERIFY_WAITS_S", (0, 0))

    class _Store:                                      # no live approvals store from a test
        def migrate(self): pass
        def resolve_pending_menus_for_session(self, s): state.setdefault("resolved", []).append(s)

    monkeypatch.setattr(G, "ApprovalStore", _Store)
    state["log"] = tmp_path / "menu-answers.jsonl"
    return state


def _pick(key="1", menu=None):
    # The web card sends the menu it rendered (`expect`); a permission prompt needs it (could-have-seen).
    menu = menu or ASK
    expect = {"question": menu.get("question") or "", "context": menu.get("context") or ""}
    resp = asyncio.run(G.handle_agent_key(_Req({"session": SESSION, "key": key, "confirm": True, "expect": expect})))
    return resp.status, json.loads(resp.text)


def _keys(state):
    return [a[3:] for a in state["sent"] if a[:1] == ("send-keys",)]


def test_an_ask_that_needs_enter_is_submitted_and_answered_only_once_gone(pane):
    status, body = _pick("1")
    assert (status, body.get("ok")) == (200, True), body
    assert _keys(pane) == [("1",), ("Enter",)], "the digit, then Enter (the 2.1.260 'Enter to select' ask)"
    assert pane["menu"] is None
    assert pane["log"].exists(), "the answer is recorded once it landed"


def test_a_second_pick_of_the_same_ask_is_refused(pane):
    assert _pick("1")[0] == 200
    status, body = _pick("1")
    assert status == 409 and body.get("ok") is False, "the question is gone: never a second 'Chose' row"
    assert _keys(pane) == [("1",), ("Enter",)]


def test_an_ask_still_up_after_enter_is_not_reported_answered(pane):
    pane["commit"] = "never"
    status, body = _pick("1")
    assert status == 502 and body.get("reason") == "unverified_submit", body
    assert not pane["log"].exists(), "nothing recorded: the question is still open"
    assert "resolved" not in pane, "its card stays up"


def test_a_permission_prompt_ends_on_its_digit_and_gets_no_enter(pane):
    pane["menu"], pane["commit"] = PERMISSION, "digit"
    status, _body = _pick("1", PERMISSION)
    assert status == 200
    assert _keys(pane) == [("1",)], "an Enter after a committed prompt would land in the composer"


def test_the_next_question_of_a_multi_question_ask_gets_no_extra_enter(pane):
    pane["commit"] = "next"
    status, _body = _pick("1")
    assert status == 200
    assert _keys(pane) == [("1",), ("Enter",)], "one Enter for the first question; the second is the operator's"
    assert pane["menu"] is NEXT_Q


def test_an_ask_its_digit_already_ended_gets_no_enter(pane):
    """An older CLI (or any menu that commits on its digit): gone on the re-read, so nothing more is pressed; an Enter
    then would land in the composer, or answer whatever came up next."""
    pane["commit"] = "digit"
    status, _body = _pick("1")
    assert status == 200
    assert _keys(pane) == [("1",)]
