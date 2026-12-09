"""The live menu and its card share one id: /agent-screen's pending_menu carries the card row's op_key.

Matching a card to the menu on screen by question text alone cannot be made right: a stale card's full
text can equal another live menu's slice, and the grace re-show reuses the pending row with no new
created_at (avatar-dev, codex gates r1/r2). The bridge keys each card on
menu_bridge_core.menu_op_key(session, question, context) of the detector's capture, so the gateway
stamps that same key on the menu it serves. It leaves it off a menu shown on part 2+ of a multi-part
question, because the bridge keys a card on the part it saw: the client falls back to text there.
A permission prompt or a codex menu is never filed as a card (the bridge refuses both), so it gets no
op_key either: a permission prompt already carries its own instance_id.
"""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import scripts.watch_gateway as G  # noqa: E402
import menu_bridge as mb  # noqa: E402

SESSION = "seat"


class _Req:
    def __init__(self):
        self.headers = {"Authorization": "Bearer fleet-tok", "User-Agent": "OrchestraOS/269 CFNetwork Darwin iOS"}
        self.query = {"session": SESSION}
        self.match_info = {}


class _FakeStore:
    def __init__(self):
        self.created = []

    def create(self, **kw):
        self.created.append(kw)
        return f"apr_{len(self.created)}"


def _perm(cmd):
    return {"kind": "permission", "question": "Do you want to proceed? [Bash]",
            "context": f"Bash command\n{cmd}\nThis command requires approval",
            "options": [{"n": "1", "label": "Yes"}, {"n": "2", "label": "No"}]}


QUESTION = {"question": "Which way should the card go?",
            "options": [{"n": "1", "label": "Left"}, {"n": "2", "label": "Right"}], "selected_n": "1"}


@pytest.fixture
def screen(monkeypatch, tmp_path):
    state = {"menu": None}

    class _AS:
        def get_agent_status(self, session):
            return {"pending_menu": state["menu"], "state": "waiting"}

    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    monkeypatch.setattr(G, "gateway_token", lambda: "fleet-tok")
    monkeypatch.setattr(G, "_PERM_INSTANCE_LEDGER", str(tmp_path / "ledger.json"), raising=False)
    monkeypatch.setattr(G, "_agent_status", lambda: _AS())
    monkeypatch.setattr(G, "_tmux_session_names", lambda: [SESSION])
    monkeypatch.setattr(G, "_capture_pane", lambda *a: "")
    monkeypatch.setattr(G, "_menu_hook_instance", lambda session, menu: None)
    monkeypatch.setattr(G, "_SERVED", G._OrderedDict())
    return state


def _served(state, menu):
    state["menu"] = menu
    return json.loads(asyncio.run(G.handle_agent_screen(_Req())).text)["pending_menu"]


def _card_key(menu):
    """The op_key the bridge files the card under for this same capture."""
    store = _FakeStore()
    assert mb.bridge_one(store, SESSION, dict(menu), 0, 100, "working") == "apr_1"
    return store.created[0]["op_key"]


@pytest.mark.parametrize("menu", [QUESTION, dict(QUESTION, context="About the deploy\nof the gateway")],
                         ids=["question", "with-context"])
def test_the_served_menu_carries_its_cards_op_key(screen, menu):
    key = _card_key(menu)
    assert key.startswith(f"menu:{SESSION}:")
    assert _served(screen, menu)["op_key"] == key


def test_one_question_about_two_things_gets_two_ids(screen):
    a, b = dict(QUESTION, context="About the API"), dict(QUESTION, context="About the gateway")
    assert _served(screen, a)["op_key"] != _served(screen, b)["op_key"]
    assert _served(screen, b)["op_key"] == _card_key(b)


def test_a_menu_the_bridge_never_files_has_no_id(screen):
    menu = _perm("echo safe")
    assert mb.bridge_one(_FakeStore(), SESSION, dict(menu), 0, 100, "working") is None
    assert "op_key" not in _served(screen, menu)


@pytest.mark.parametrize("menu", [dict(QUESTION, menu_family="codex", answer_in_terminal=True),
                                  dict(QUESTION, answer_in_terminal=True)],
                         ids=["codex", "answer-in-terminal"])
def test_an_answer_in_terminal_menu_is_filed_and_carries_its_cards_id(screen, menu):
    """Every in-agent menu is a card (gm msg_6a89cd64): a codex menu is filed too, as a card no device may answer,
    and the live menu links to it by the same op_key."""
    store = _FakeStore()
    assert mb.bridge_one(store, SESSION, dict(menu), 0, 100, "working") is not None
    assert _served(screen, menu)["op_key"] == _card_key(menu)


def test_a_later_part_of_a_multi_part_question_has_no_id(screen):
    part2 = dict(QUESTION, multipart=True, part_count=2, part_index=1)
    assert "op_key" not in _served(screen, part2)
    assert _served(screen, dict(part2, part_index=0))["op_key"] == _card_key(QUESTION)
