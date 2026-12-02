"""A bare digit never "answers" a multi-select (checkbox) menu.

In a Claude Code multi-select AskUserQuestion a digit only ticks a box; nothing commits until
Submit. /agent-key's single-digit path used to send the digit anyway, record a menu answer and
return 200 {"ok": true}, so the dashboard showed the question answered while it stayed open on
the pane (and its mirrored card stayed on the phone). The gateway now refuses that digit with
423 reason "multi_select" and types nothing; a multi-select answer goes through Submit.
"""
import asyncio
import json

import pytest

import scripts.watch_gateway as G

SESSION = "seat"
UA = "Mozilla/5.0 dashboard"

OPTS = [{"n": "1", "label": "Photos library", "checked": False},
        {"n": "2", "label": "App VM images", "checked": False},
        {"n": "3", "label": "Type something", "input_kind": "free_text"},
        {"n": "4", "label": "Chat about this", "input_kind": "chat"}]
CHECKBOX = {"kind": "options", "question": "Which folders should move?", "options": OPTS,
            "checkbox": True, "has_submit": True}
SINGLE = {"kind": "options", "question": "Which folder should move?", "options": OPTS}


class _Req:
    def __init__(self, payload):
        self.headers = {"Authorization": "Bearer fleet-tok", "User-Agent": UA}
        self._payload = payload
        self.query = {}
        self.match_info = {}

    async def json(self):
        return self._payload


@pytest.fixture
def screen(monkeypatch, tmp_path):
    state = {"menu": CHECKBOX, "sent": [], "free_text": []}

    class _AS:
        def get_agent_status(self, session):
            return {"pending_menu": state["menu"], "state": "waiting"}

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
    monkeypatch.setattr(G, "menu_resume_free_text",
                        lambda *a: state["free_text"].append(a) or (True, {}))

    class _R:
        returncode = 0

    def tmux(*a):
        # The pane: Enter ends a single-choice menu the digit only highlighted (2.1.260 AskUserQuestion).
        state["sent"].append(a)
        if "Enter" in a:
            state["menu"] = None
        return _R()

    monkeypatch.setattr(G, "_tmux", tmux)
    monkeypatch.setattr(G, "AGENT_KEY_DIGIT_SETTLE_S", 0)
    monkeypatch.setattr(G, "MENU_COMMIT_VERIFY_WAITS_S", (0, 0))
    state["log"] = tmp_path / "menu-answers.jsonl"
    return state


def _tap(payload, confirm=True):
    resp = asyncio.run(G.handle_agent_key(_Req({"session": SESSION, "confirm": confirm, **payload})))
    return resp.status, json.loads(resp.text)


def test_a_digit_on_a_checkbox_menu_is_refused_and_types_nothing(screen):
    status, body = _tap({"key": "2"})
    assert status == 423 and body["reason"] == "multi_select" and body["ok"] is False
    assert "Nothing was sent" in body["error"]
    assert screen["sent"] == [], "no key reached the pane"
    assert not screen["log"].exists(), "no menu answer was recorded"


def test_free_text_on_a_checkbox_menu_is_refused_too(screen):
    status, body = _tap({"key": "3", "text": "only the VM images"})
    assert status == 423 and body["reason"] == "multi_select"
    assert screen["free_text"] == [] and screen["sent"] == []


def test_a_digit_on_a_single_choice_menu_still_answers_it(screen):
    screen["menu"] = SINGLE
    status, body = _tap({"key": "2"})
    assert status == 200 and body == {"ok": True, "sent": "2"}
    # The digit, then Enter: the single-choice ask was still up after the digit (test_agent_key_digit_submits.py).
    assert screen["sent"] == [("send-keys", "-t", G._st(SESSION), "2"), ("send-keys", "-t", G._st(SESSION), "Enter")]


def test_the_refusal_comes_before_the_confirm_phase(screen):
    """A voice client is not asked "Send 2?" and then refused."""
    status, body = _tap({"key": "2"}, confirm=False)
    assert status == 423 and body["reason"] == "multi_select"


def test_chat_about_this_on_a_checkbox_menu_still_goes_through(screen):
    """Not a box: an action below the options whose digit ends the question, as on a single-choice menu."""
    status, body = _tap({"key": "4"})
    assert status == 200 and body == {"ok": True, "sent": "4"}
    assert screen["sent"] == [("send-keys", "-t", G._st(SESSION), "4")]
