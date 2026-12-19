"""A person's "Clear it and send mine" (clear_draft): Shaw's stranded-draft defect (gm msg_02cb4aa0).

The gm input box held a stranded "/login"; the only way past it was "send together", which would have glued it onto
his sign-in code. clear_draft (only with force) empties the box first and types the words only once the box reads
empty; otherwise nothing is typed (409 clear_unverified, with what the box still holds).

The fake pane below behaves as Claude Code 2.1.284 did in the lab (2026-12-19): C-u empties the last row of the draft
(a C-u on an empty row does nothing), BSpace on an empty row joins it to the row above (else deletes a character),
typed text lands on the last row, Enter submits the box. The box is read joined (the detector's box finder reads every
wrapped row), as on the real screen. Two real Claude Code 2.1.284 screens (fixtures/claude-2.1.284/clear_draft_*) pin
the reads on a slash-menu draft and on the cleared box with its dim suggestion.

State: the repo's root conftest.py points ORCHESTRA_DIR, WATCH_GATEWAY_INJECT_JOURNAL_DIR and PANE_LOCK_DIR at a
per-run fence at import, so the journal rows and pane locks here never touch live state.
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
    def __init__(self, draft="", stuck=False, menu_after_clear=False, on_key=None, on_capture=None, fail_type=False):
        self.rows = draft.split("\n") if draft else [""]
        self.stuck = stuck                    # a box the keys do not empty (the clear must not be trusted)
        self.menu_after_clear = menu_after_clear
        self.on_key = on_key                  # called after every key: a person typing at the pane, a menu opening
        self.on_capture = on_capture          # called before every capture: text that lands between two looks
        self.fail_type = fail_type            # the typing keystroke fails (send_failed)
        self.menu = False
        self.keys, self.submitted = [], []

    def typed(self):
        return " ".join(r for r in self.rows if r)

    def screen(self):
        if self.menu or (self.menu_after_clear and not "".join(self.rows) and self.keys):
            return "Claude needs your permission to run Bash\n 1. Yes\n 2. No\n"
        body = "\n  ".join(self.rows)
        return f"some output\n❯ {body}\n"

    def __call__(self, *args, timeout=5):
        if args[0] == "capture-pane":
            if self.on_capture:
                self.on_capture(self)
            return types.SimpleNamespace(returncode=0, stdout=self.screen())
        if args[0] == "list-clients":
            return types.SimpleNamespace(returncode=0, stdout="")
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
                if self.fail_type:
                    return types.SimpleNamespace(returncode=1, stdout="")
                self.rows[-1] += k[1]
            elif k == ["Enter"]:
                self.submitted.append("\n".join(self.rows))
                self.rows = [""]
            if self.on_key:
                self.on_key(self, k)
        return types.SimpleNamespace(returncode=0, stdout="")


class _Det:
    def __init__(self, pane, runtime="claude", state=None):
        self.pane, self.runtime, self.state = pane, runtime, state

    def get_agent_status(self, sess):
        typed = self.pane.typed()
        return {"state": self.state or ("stranded_input" if typed else "idle"), "activity": "",
                "process": {"runtime": self.runtime},
                **({"stranded": {"text": typed[:200], "age_s": 30}} if typed else {})}

    def _find_chrome(self, stripped, raw_lines=None):
        # the whole box, read joined (every row of a draft), as the detector's box finder does
        if not any(G._is_prompt_line(ln) for ln in stripped):
            return None
        return {"composer_text": self.pane.typed()}


@pytest.fixture
def env(monkeypatch):
    def make(draft="", runtime="claude", state=None, **kw):
        pane = FakePane(draft, **kw)
        monkeypatch.setattr(G, "_tmux", pane)
        det = _Det(pane, runtime, state)
        monkeypatch.setattr(G, "_agent_status", lambda: det)
        monkeypatch.setattr(G, "INJECT_INGEST_WAIT_S", 0.0)
        monkeypatch.setattr(G, "_headless_seat_for", lambda s: None)
        import time as _t
        monkeypatch.setattr(_t, "sleep", lambda s: None)
        return pane
    return make


def _typed(pane):
    return [k[1] for k in pane.keys if k[:1] == ["-l"]]


_AUTO = object()


def _send(text, pane=None, draft=_AUTO, **kw):
    """A person's clear_draft send; the draft is what the box holds now (what the person saw) unless given."""
    if draft is _AUTO:
        draft = pane.typed() if pane is not None else ""
    return G.verified_inject("tgt", text, True, source="person", clear_draft=True, draft=draft, **kw)


# ---- the defect ------------------------------------------------------------------------------------------------------
def test_a_stranded_slash_login_is_cleared_and_only_the_code_is_sent(env):
    pane = env("/login")
    ok, info = _send("ABCD-1234-code", pane)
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
    ok, info = _send("mine", pane)
    assert ok, info
    assert pane.submitted == ["mine"]
    assert ["BSpace"] in pane.keys, "an empty row is joined with BSpace, as measured"


def test_a_box_that_does_not_empty_types_nothing(env):
    pane = env("/login", stuck=True)
    ok, info = _send("ABCD", pane)
    assert not ok and info["reason"] == "clear_unverified"
    assert info["composer_text"] == "/login" and info["can_clear"] is True
    assert _typed(pane) == [] and pane.submitted == []


def test_the_draft_the_person_saw_must_still_be_there(env):
    pane = env("/login and more typed since")
    ok, info = _send("ABCD", pane, draft="/login")
    assert not ok and info["reason"] == "clear_unverified"
    assert info["composer_text"] == "/login and more typed since"
    assert pane.keys == [], "nothing cleared, nothing typed"


def test_the_draft_the_person_saw_matches(env):
    pane = env("/login")
    ok, info = _send("ABCD", pane, draft="/login")
    assert ok and pane.submitted == ["ABCD"]


def test_an_empty_box_is_sent_as_usual(env):
    pane = env("")
    ok, info = _send("hello", pane)
    assert ok and pane.submitted == ["hello"] and info["cleared_draft"] == ""


def test_a_menu_that_opens_during_the_clear_types_nothing(env):
    pane = env("/login", menu_after_clear=True)
    ok, info = _send("ABCD", pane)
    assert not ok and _typed(pane) == []


@pytest.mark.parametrize("runtime", ["codex", "gemini", "grok"])
def test_another_runtime_is_not_cleared(env, runtime):
    pane = env("/login", runtime=runtime)
    ok, info = _send("ABCD", pane)
    assert not ok and info["reason"] == "clear_unverified" and info["can_clear"] is False
    assert pane.keys == []


def test_a_headless_seat_is_not_cleared(env, monkeypatch):
    pane = env("/login")
    monkeypatch.setattr(G, "_headless_seat_for", lambda s: "tgt")
    ok, info = _send("ABCD", pane)
    assert not ok and info["reason"] == "clear_unverified" and info["can_clear"] is False
    assert pane.keys == []


def test_a_clear_that_runs_past_its_key_budget_types_nothing(env, monkeypatch):
    monkeypatch.setattr(G, "CLEAR_DRAFT_MAX_KEYS", 2)
    pane = env("a\nb\nc\nd\ne")
    ok, info = _send("ABCD", pane)
    assert not ok and info["reason"] == "clear_unverified" and _typed(pane) == []


# ---- the clear removes only what the person saw (review r1: B1, B2) ------------------------------------------------
def test_a_send_without_the_draft_the_person_saw_touches_nothing(env):
    pane = env("/login")
    ok, info = _send("ABCD", pane, draft=None)
    assert not ok and info["reason"] == "clear_unverified" and pane.keys == []


def test_someone_typing_during_the_clear_stops_it_and_their_words_stay(env):
    def person_types(p, k):
        if k == ["C-u"] and not any("ZZ" in r for r in p.rows):
            p.rows[-1] += "ZZ"                # lands right after the first C-u took the last row
    pane = env("aaa\nbbb", on_key=person_types)
    ok, info = _send("ABCD", pane)
    assert not ok and info["reason"] == "clear_unverified"
    assert info["activity"] == G.CLEAR_STOPPED_WORDS
    assert "ZZ" in info["composer_text"] and "ZZ" in pane.typed(), "the person's words are never cleared"
    assert info["cleared_draft"] == "bbb", "the keys that DID land say what they took out"
    assert pane.keys == [["C-u"]], "no key after the box stopped shrinking"
    assert _typed(pane) == [] and pane.submitted == []


def test_text_that_lands_between_the_draft_check_and_the_clear_is_not_cleared(env):
    pane = env("/login more")
    removed, left, why = G._clear_composer("tgt", "/login")
    assert (removed, left, why) == ("", "/login more", "changed") and pane.keys == []


def test_a_menu_already_open_refuses_before_any_key(env):
    pane = env("/login")
    pane.menu = True
    ok, info = _send("ABCD", pane, draft="/login")
    assert not ok and info.get("composer_text") is None and pane.keys == []


def test_a_box_that_cannot_be_read_is_never_reported_empty(env):
    looks = {"n": 0}

    def menu_on_the_clears_first_look(p):
        looks["n"] += 1
        p.menu = looks["n"] >= 2              # the gates' look sees the box; the clear's first look a menu
    pane = env("/login", on_capture=menu_on_the_clears_first_look)
    ok, info = _send("ABCD", pane, draft="/login")
    assert not ok and info["reason"] == "clear_unverified" and info["box_unreadable"] is True
    assert "composer_text" not in info, "never '' : the draft may still be there"
    assert pane.keys == []


def test_a_menu_that_opens_half_way_is_reported_unreadable(env):
    pane = env("/login", menu_after_clear=True)
    ok, info = _send("ABCD", pane)
    assert not ok and info["box_unreadable"] is True and "composer_text" not in info
    assert _typed(pane) == []


# ---- the words go only into a box that reads empty (review r1 minor; grok r1 a) ------------------------------------
def _refill_after_clear(text="later words"):
    """Text appears in the box AFTER the clear verified it empty (the clear's own read), before the words go in."""
    seen = {"armed": False, "n": 0}

    def on_capture(p):
        if not seen["armed"] and p.keys and not p.typed() and not p.submitted:
            seen["armed"] = True
        elif seen["armed"]:
            seen["n"] += 1
            if seen["n"] == 1 and not p.typed():
                p.rows = [text]
    return on_capture


@pytest.mark.parametrize("state,interrupt", [(None, False), ("working", False), ("working", True)])
def test_text_after_a_verified_clear_is_never_appended_to(env, state, interrupt):
    pane = env("/login", state=state, on_capture=_refill_after_clear())
    ok, info = _send("ABCD", pane, interrupt=interrupt)
    assert not ok, info
    assert _typed(pane) == [] and pane.submitted == [], "nothing typed onto the later text"
    assert pane.typed() == "later words"
    assert info["cleared_draft"] == "/login", "the person is told the box was emptied"
    assert ["Escape"] not in pane.keys


def test_post_clear_refusals_say_the_box_was_emptied(env, monkeypatch):
    pane = env("/login")

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(G.inject_journal, "record", boom)
    ok, info = _send("ABCD", pane)
    assert not ok and info["reason"] == "journal_unwritable" and info["cleared_draft"] == "/login"
    assert _typed(pane) == []


def test_a_typing_failure_after_the_clear_says_the_box_was_emptied(env):
    pane = env("/login", fail_type=True)
    ok, info = _send("ABCD", pane)
    assert not ok and info["reason"] == "send_failed" and info["cleared_draft"] == "/login"


def test_mail_asking_for_clear_draft_is_refused_never_forced(env):
    pane = env("/login")
    ok, info = G.verified_inject("tgt", "ABCD", True, source="mail", clear_draft=True, draft="/login")
    assert not ok and info["reason"] == "clear_unverified" and pane.keys == []


# ---- real Claude Code 2.1.284 screens (lab, 2026-12-19) -------------------------------------------------------------
_FIX = Path(__file__).resolve().parent / "fixtures" / "claude-2.1.284"


def _real(name):
    return (_FIX / f"clear_draft_{name}.ansi.txt").read_text()


def test_real_screens_read_as_the_clear_needs():
    G._agent_status_mod = None                         # the real detector's box finder, not a fake
    menu, cleared, multi = _real("login_menu"), _real("login_cleared"), _real("multi_line")
    assert G._pane_has_composer(G._strip_ansi(menu)) and G._typed_on_prompt_line(menu) == "/login"
    assert G._pane_has_composer(G._strip_ansi(cleared)) and G._typed_on_prompt_line(cleared) == "", \
        "the dim suggestion in an empty box is not text"
    assert G._typed_on_prompt_line(multi) == "first line second line"


def test_a_real_slash_menu_draft_is_cleared_with_one_key(monkeypatch):
    G._agent_status_mod = None
    screens = {"now": _real("login_menu")}
    keys = []

    def tmux(*args, timeout=5):
        if args[0] == "capture-pane":
            return types.SimpleNamespace(returncode=0, stdout=screens["now"])
        if args[0] == "send-keys":
            keys.append(list(args[3:]))
            if list(args[3:]) == ["C-u"]:
                screens["now"] = _real("login_cleared")
        return types.SimpleNamespace(returncode=0, stdout="")
    monkeypatch.setattr(G, "_tmux", tmux)
    import time as _t
    monkeypatch.setattr(_t, "sleep", lambda s: None)
    assert G._clear_composer("tgt", "/login") == ("/login", "", None)
    assert keys == [["C-u"]]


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
    status, out = http({"session": "tgt", "text": "ABCD", "force": True, "clear_draft": True, "draft": "/login",
                        "accepts": ["held"]})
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
    status, out = http({"session": "tgt", "text": "ABCD", "force": True, "clear_draft": True, "draft": "/login"})
    assert status == 409 and out["reason"] == "clear_unverified" and pane.keys == []


def test_http_composer_hold_carries_can_clear(env, http):
    env("/login")
    status, out = http({"session": "tgt", "text": "ABCD", "accepts": ["held"]})
    assert status == 409 and out["composer_text"] == "/login" and out["can_clear"] is True


def test_http_clear_draft_without_the_draft_is_a_400(env, http):
    pane = env("/login")
    status, out = http({"session": "tgt", "text": "ABCD", "force": True, "clear_draft": True})
    assert status == 400 and "draft" in out["error"] and pane.keys == []


def test_http_a_held_send_after_the_clear_says_the_box_was_emptied(env, http, monkeypatch):
    seen = {"armed": False}

    def menu_after_clear(p):
        # the clear's own read finds the box empty; on the next look a permission menu has replaced it
        if seen["armed"]:
            p.menu = True
        elif p.keys and not p.typed():
            seen["armed"] = True
    pane = env("/login", state="working", on_capture=menu_after_clear)
    monkeypatch.setattr(G, "_hold_for_boundary", lambda *a, **k: "msg_test_hold")
    monkeypatch.setattr(G, "_schedule_person_kick", lambda *a, **k: None)
    status, out = http({"session": "tgt", "text": "ABCD", "force": True, "clear_draft": True, "draft": "/login",
                        "accepts": ["held"]})
    assert out.get("held") is True, out
    assert out["cleared_draft"] == "/login" and G.CLEARED_THEN_HELD_WORDS in out["activity"]
    assert _typed(pane) == []


def test_http_a_clear_refused_before_it_ran_is_never_held(env, http, monkeypatch):
    # a starting CLI (held for a plain send) refuses before the clear: the draft is still there, so a held row would
    # only wait behind it. The live answer: nothing cleared, nothing typed.
    pane = env("/login")
    monkeypatch.setattr(G, "_hold_for_boundary", lambda *a, **k: pytest.fail("never held"))
    monkeypatch.setattr(G, "_agent_status", lambda: types.SimpleNamespace(
        get_agent_status=lambda s: {"state": "stranded_input", "process": {"runtime": "claude"},
                                    "stranded": {"text": "/login", "age_s": 30}},
        get_process_uptime_s=lambda s: 3))
    status, out = http({"session": "tgt", "text": "ABCD", "force": True, "clear_draft": True, "draft": "/login",
                        "accepts": ["held"]})
    assert status != 200 and not out.get("held") and "cleared_draft" not in out, out
    assert pane.keys == []
