"""A person's "Clear it and send mine" (clear_draft): Shaw's stranded-draft defect (gm msg_02cb4aa0).

The gm input box held a stranded "/login"; the only way past it was "send together", which would have glued it onto
his sign-in code. clear_draft (only with force) empties the box first and types the words only once the box reads
empty; otherwise nothing is typed (409 clear_unverified, with what the box still holds).

The fake pane below behaves as Claude Code 2.1.284 did in the lab (2026-12-19): C-u empties the last row of the draft
(a C-u on an empty row does nothing), BSpace on an empty row joins it to the row above (else deletes a character),
typed text lands on the last row, Enter submits the box.
"""
import asyncio
import importlib
import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
G = importlib.import_module("watch_gateway")


class FakePane:
    def __init__(self, draft="", stuck=False, menu_after_clear=False):
        self.rows = draft.split("\n") if draft else [""]
        self.stuck = stuck                    # a box the keys do not empty (the clear must not be trusted)
        self.menu_after_clear = menu_after_clear
        self.keys, self.submitted = [], []

    def screen(self):
        if self.menu_after_clear and not "".join(self.rows) and self.keys:
            return "Claude needs your permission to run Bash\n 1. Yes\n 2. No\n"
        body = "\n  ".join(self.rows)
        return f"some output\n❯ {body}\n"

    def __call__(self, *args, timeout=5):
        if args[0] == "capture-pane":
            return types.SimpleNamespace(returncode=0, stdout=self.screen())
        if args[0] == "send-keys":
            k = list(args[3:])
            self.keys.append(k)
            if not self.stuck:
                if k == ["C-u"]:
                    self.rows[-1] = ""
                elif k == ["BSpace"]:
                    if self.rows[-1] == "" and len(self.rows) > 1:
                        self.rows.pop()
                    else:
                        self.rows[-1] = self.rows[-1][:-1]
            if k[:1] == ["-l"]:
                self.rows[-1] += k[1]
            elif k == ["Enter"]:
                self.submitted.append("\n".join(self.rows))
                self.rows = [""]
        return types.SimpleNamespace(returncode=0, stdout="")


class _Det:
    def __init__(self, pane, runtime="claude"):
        self.pane, self.runtime = pane, runtime

    def get_agent_status(self, sess):
        typed = "".join(self.pane.rows)
        return {"state": "stranded_input" if typed else "idle", "activity": "",
                "process": {"runtime": self.runtime},
                **({"stranded": {"text": typed[:200], "age_s": 30}} if typed else {})}


@pytest.fixture
def env(monkeypatch):
    def make(draft="", runtime="claude", **kw):
        pane = FakePane(draft, **kw)
        monkeypatch.setattr(G, "_tmux", pane)
        monkeypatch.setattr(G, "_agent_status", lambda: _Det(pane, runtime))
        monkeypatch.setattr(G, "INJECT_INGEST_WAIT_S", 0.0)
        monkeypatch.setattr(G, "_headless_seat_for", lambda s: None)
        import time as _t
        monkeypatch.setattr(_t, "sleep", lambda s: None)
        return pane
    return make


def _typed(pane):
    return [k[1] for k in pane.keys if k[:1] == ["-l"]]


def _send(text, **kw):
    return G.verified_inject("tgt", text, True, source="person", clear_draft=True, **kw)


# ---- the defect ------------------------------------------------------------------------------------------------------
def test_a_stranded_slash_login_is_cleared_and_only_the_code_is_sent(env):
    pane = env("/login")
    ok, info = _send("ABCD-1234-code")
    assert ok, info
    assert info["cleared_draft"] == "/login"
    assert pane.submitted == ["ABCD-1234-code"], "the code went in alone, never glued to /login"
    assert ["Escape"] not in pane.keys, "Escape interrupts a running turn: never used to clear"


def test_without_clear_draft_force_still_appends_as_before(env):
    pane = env("/login")
    ok, info = G.verified_inject("tgt", "ABCD", True, source="person")
    assert ok and pane.submitted == ["/loginABCD"], "force alone keeps its old meaning"
    assert "cleared_draft" not in info


def test_a_multi_line_draft_is_cleared_row_by_row(env):
    pane = env("first line\n\nthird line")
    ok, info = _send("mine")
    assert ok, info
    assert pane.submitted == ["mine"]
    assert ["BSpace"] in pane.keys, "an empty row is joined with BSpace, as measured"


def test_a_box_that_does_not_empty_types_nothing(env):
    pane = env("/login", stuck=True)
    ok, info = _send("ABCD")
    assert not ok and info["reason"] == "clear_unverified"
    assert info["composer_text"] == "/login" and info["can_clear"] is True
    assert _typed(pane) == [] and pane.submitted == []


def test_the_draft_the_person_saw_must_still_be_there(env):
    pane = env("/login and more typed since")
    ok, info = _send("ABCD", draft="/login")
    assert not ok and info["reason"] == "clear_unverified"
    assert info["composer_text"] == "/login and more typed since"
    assert pane.keys == [], "nothing cleared, nothing typed"


def test_the_draft_the_person_saw_matches(env):
    pane = env("/login")
    ok, info = _send("ABCD", draft="/login")
    assert ok and pane.submitted == ["ABCD"]


def test_an_empty_box_is_sent_as_usual(env):
    pane = env("")
    ok, info = _send("hello")
    assert ok and pane.submitted == ["hello"] and info["cleared_draft"] == ""


def test_a_menu_that_opens_during_the_clear_types_nothing(env):
    pane = env("/login", menu_after_clear=True)
    ok, info = _send("ABCD")
    assert not ok and _typed(pane) == []


@pytest.mark.parametrize("runtime", ["codex", "gemini", "grok"])
def test_another_runtime_is_not_cleared(env, runtime):
    pane = env("/login", runtime=runtime)
    ok, info = _send("ABCD")
    assert not ok and info["reason"] == "clear_unverified" and info["can_clear"] is False
    assert pane.keys == []


def test_a_headless_seat_is_not_cleared(env, monkeypatch):
    pane = env("/login")
    monkeypatch.setattr(G, "_headless_seat_for", lambda s: "tgt")
    ok, info = _send("ABCD")
    assert not ok and info["reason"] == "clear_unverified" and info["can_clear"] is False
    assert pane.keys == []


def test_a_clear_that_runs_past_its_key_budget_types_nothing(env, monkeypatch):
    monkeypatch.setattr(G, "CLEAR_DRAFT_MAX_KEYS", 2)
    pane = env("a\nb\nc\nd\ne")
    ok, info = _send("ABCD")
    assert not ok and info["reason"] == "clear_unverified" and _typed(pane) == []


# ---- can_clear on the composer hold ----------------------------------------------------------------------------------
def test_the_composer_hold_says_the_box_can_be_cleared(env):
    env("/login")
    ok, info = G.verified_inject("tgt", "ABCD", False, source="person")
    assert not ok and info.get("composer_text") == "/login" and info["can_clear"] is True


def test_the_composer_hold_of_another_runtime_says_it_cannot(env):
    env("/login", runtime="codex")
    ok, info = G.verified_inject("tgt", "ABCD", False, source="person")
    assert not ok and info["can_clear"] is False


# ---- the HTTP handler --------------------------------------------------------------------------------------------------
class _Req:
    def __init__(self, payload, actor="operator:web"):
        self.headers = {"Authorization": "Bearer t", "X-Actor": actor}
        self._p, self.query, self.match_info = payload, {}, {}
        self.remote = "127.0.0.1"

    async def json(self):
        return self._p


@pytest.fixture
def http(env, monkeypatch):
    monkeypatch.setattr(G, "_authorized", lambda r: True)
    monkeypatch.setattr(G, "_protected_refusal", lambda r, s: None)
    monkeypatch.setattr(G, "_tmux_session_names", lambda: {"tgt"})
    monkeypatch.setattr(G, "_person_instant", lambda *a: True)
    monkeypatch.setattr(G, "_person_surface", lambda r: True)

    async def _rec(*a, **k):
        return None
    monkeypatch.setattr(G, "_record_operator_message", _rec)
    monkeypatch.setattr(G, "_record_steered", lambda *a: None)

    def post(body):
        r = asyncio.run(G.handle_agent_message(_Req(body)))
        return r.status, json.loads(r.body)
    return post


def test_http_clear_and_send(env, http):
    pane = env("/login")
    status, out = http({"session": "tgt", "text": "ABCD", "force": True, "clear_draft": True, "draft": "/login",
                        "accepts": ["held"]})
    assert status == 200 and out["delivered"] and out["cleared_draft"] == "/login"
    assert pane.submitted == ["ABCD"]


def test_http_clear_unverified_is_a_409_never_held(env, http):
    pane = env("/login", stuck=True)
    status, out = http({"session": "tgt", "text": "ABCD", "force": True, "clear_draft": True, "accepts": ["held"]})
    assert status == 409 and out["reason"] == "clear_unverified" and out["busy"] is True
    assert out["composer_text"] == "/login" and not out.get("held")
    assert pane.submitted == []


def test_http_clear_draft_without_force_is_a_400(env, http):
    pane = env("/login")
    status, out = http({"session": "tgt", "text": "ABCD", "clear_draft": True})
    assert status == 400 and pane.keys == []


def test_http_clear_draft_from_automation_is_refused(env, http, monkeypatch):
    pane = env("/login")
    monkeypatch.setattr(G, "_person_instant", lambda *a: False)
    status, out = http({"session": "tgt", "text": "ABCD", "force": True, "clear_draft": True})
    assert status == 409 and out["reason"] == "clear_unverified" and pane.keys == []


def test_http_composer_hold_carries_can_clear(env, http):
    env("/login")
    status, out = http({"session": "tgt", "text": "ABCD", "accepts": ["held"]})
    assert status == 409 and out["composer_text"] == "/login" and out["can_clear"] is True
