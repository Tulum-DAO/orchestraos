"""The menu card INSIDE an agent's chat reads like its Approvals card (Shaw 2026-12-17, via ios-watch-dev msg_1e4c5239).

/agent-screen's pending_menu and the /agent-menu-capture response carry the agent's own words (menu_structured:
the full question, clean labels, details, previews, Recommended as a flag, notes) when they match the screen, and
the scrape exactly as before when they don't. The card's op_key, the walk written to the store and the detector's
own dict keep the pane's text. /agent-key accepts a pick whose `expect` names either the pane question or the full
one, and still refuses a different menu.
"""
import asyncio
import copy
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import watch_gateway as G  # noqa: E402
import menu_structured as MS  # noqa: E402
from test_menu_read_bridge import box, read, rows, SESSION as CAP_SESSION  # noqa: E402,F401

SESSION = "seat"
INSTANCE = "toolu_01TEST"
PANE_Q = "Which layout should the TEST status page use?"
FULL_Q = "Which layout should the TEST status page use? It is the page people open first in the morning."
ASK = [{"question": FULL_Q, "header": "Layout", "multiSelect": False, "options": [
    {"label": "One page (Recommended)", "description": "Status and logs on one page.", "preview": "| status |\n| logs |"},
    {"label": "Two tabs", "description": "Status and logs on two tabs.", "preview": "[status] [logs]"}]}]


def _live():
    opts = [{"n": "1", "label": "One page (Recommended)"}, {"n": "2", "label": "Two tabs"},
            {"n": "3", "label": "Type something."}]
    return {"kind": "options", "question": PANE_Q, "context": "", "options": opts, "selected_n": "1",
            "menu_family": "claude", "part_count": 1, "part_index": 0,
            "parts": [{"index": 0, "question": PANE_Q, "select": "single", "options": opts}]}


def _fake_log(ask_by_instance):
    """overlay_from_log with the agent's ask found by instance (the real overlay() lays it on)."""
    def f(session, menu):
        q = ask_by_instance.get(menu.get("instance"))
        return MS.overlay(menu, copy.deepcopy(q)) if q else False
    return f


class _Req:
    def __init__(self):
        self.headers = {"Authorization": "Bearer fleet-tok", "User-Agent": "OrchestraUltra/384 CFNetwork Darwin iOS"}
        self.query = {"session": SESSION}
        self.match_info = {}


@pytest.fixture
def screen(monkeypatch, tmp_path):
    state = {"menu": _live(), "instance": INSTANCE}

    class _AS:
        def get_agent_status(self, session):
            return {"pending_menu": state["menu"], "state": "waiting"}

    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    monkeypatch.setattr(G, "gateway_token", lambda: "fleet-tok")
    monkeypatch.setattr(G, "_PERM_INSTANCE_LEDGER", str(tmp_path / "ledger.json"), raising=False)
    monkeypatch.setattr(G, "_agent_status", lambda: _AS())
    monkeypatch.setattr(G, "_tmux_session_names", lambda: [SESSION])
    monkeypatch.setattr(G, "_capture_pane", lambda *a: "")
    monkeypatch.setattr(G, "_menu_hook_instance", lambda session, menu: state["instance"] if menu else None)
    monkeypatch.setattr(G, "_SERVED", G._OrderedDict())
    monkeypatch.setattr(MS, "overlay_from_log", _fake_log({INSTANCE: ASK}))
    return state


def _served(state):
    return json.loads(asyncio.run(G.handle_agent_screen(_Req())).text)["pending_menu"]


# ------------------------------------------------------------------------------------------- /agent-screen

def test_the_chat_menu_carries_the_agents_own_words(screen):
    pm = _served(screen)
    assert pm["question"] == FULL_Q and pm["question_visible"] == PANE_Q and pm["structured"] is True
    o1, o2, o3 = pm["options"]
    assert (o1["label"], o1["recommended"], o1["detail"], o1["notes"]) == ("One page", True, "Status and logs on one page.", True)
    assert o1["preview"] == "| status |\n| logs |" and o1["screen_label"] == "One page (Recommended)"
    assert (o2["label"], o2.get("recommended"), o2["preview"]) == ("Two tabs", None, "[status] [logs]")
    assert o3["label"] == "Type something." and o3["input_kind"] == "free_text"     # the stamp survives
    assert pm["parts"][0]["tab_label"] == "Layout" and pm["instance"] == INSTANCE


def test_the_op_key_and_the_detectors_dict_keep_the_pane_text(screen, monkeypatch):
    monkeypatch.setattr(MS, "overlay_from_log", lambda s, m: False)
    plain = _served(screen)
    monkeypatch.setattr(MS, "overlay_from_log", _fake_log({INSTANCE: ASK}))
    before = copy.deepcopy(screen["menu"])
    rich = _served(screen)
    assert rich["op_key"] == plain["op_key"] and rich["op_key"]
    assert screen["menu"] == before                 # the detector's menu is never written to


@pytest.mark.parametrize("change", [
    lambda st, mp: st.update(instance=None),                                  # no instance: no ask to read
    lambda st, mp: st.update(instance="toolu_other"),                          # an ask that isn't this menu
    lambda st, mp: mp.setattr(MS, "overlay_from_log", lambda s, m: (_ for _ in ()).throw(RuntimeError("log"))),
    lambda st, mp: st["menu"]["options"][0].update(label="Something else"),   # the screen is not the agent's
])
def test_no_match_serves_the_scrape_as_before_never_an_empty_card(screen, monkeypatch, change):
    change(screen, monkeypatch)
    pm = _served(screen)
    assert pm["question"] == PANE_Q and "structured" not in pm and "question_visible" not in pm
    assert [o["label"] for o in pm["options"]][1:] == ["Two tabs", "Type something."]


@pytest.mark.parametrize("menu", [
    dict(_live(), kind="permission"), dict(_live(), menu_family="codex"), dict(_live(), menu_family="agy")])
def test_permission_codex_and_agy_menus_are_never_rewritten(screen, monkeypatch, menu):
    called = []
    monkeypatch.setattr(MS, "overlay_from_log", lambda s, m: called.append(1) or False)
    screen["menu"] = menu
    pm = _served(screen)
    assert pm["question"] == PANE_Q and not called


# ------------------------------------------------------------------------------------------- /agent-menu-capture

CAP_ASK = [
    {"question": "Which colour? (a) The header uses it everywhere.", "header": "Colour", "options": [
        {"label": "Blue", "description": "Calm."}, {"label": "Green", "description": "Fresh."}]},
    {"question": "Which sizes? (a) Pick every size we print.", "header": "Sizes", "multiSelect": True, "options": [
        {"label": "Small", "description": "A5."}, {"label": "Large", "description": "A3."}]},
    {"question": "Which finish? (a) Paper finish.", "header": "Finish", "options": [
        {"label": "Matte", "description": "No glare."}, {"label": "Gloss", "description": "Shiny."}]}]


def test_the_capture_response_is_structured_but_the_stored_walk_is_not(box, monkeypatch):
    monkeypatch.setattr(MS, "overlay_from_log",
                        lambda s, m: MS.overlay(m, copy.deepcopy(CAP_ASK)) if s == CAP_SESSION else False)
    from approval_schema import ApprovalStore
    handed = []
    real_hydrate = ApprovalStore.hydrate_menu

    def hydrate(self, session, walk, *a, **kw):
        handed.append((walk, copy.deepcopy(walk)))        # the walk object, and what it held when handed over
        return real_hydrate(self, session, walk, *a, **kw)
    monkeypatch.setattr(ApprovalStore, "hydrate_menu", hydrate)
    status, body = read(box)
    assert status == 200 and body["structured"] is True
    assert [p["question"] for p in body["parts"]] == [q["question"] for q in CAP_ASK]
    assert [p["tab_label"] for p in body["parts"]] == ["Colour", "Sizes", "Finish"]
    assert body["parts"][1]["options"][1]["detail"] == "A3."
    # the walk handed to the store is never rewritten afterwards by the response's overlay (hydrate_menu lays the row's
    # own overlay on its own copy)
    assert handed and all(walk == snap for walk, snap in handed)
    assert [p["question"] for p in handed[0][0]["parts"]] == ["Which colour? (a)", "Which sizes? (a)", "Which finish? (a)"]


def test_the_capture_response_falls_back_to_the_walk(box, monkeypatch):
    monkeypatch.setattr(MS, "overlay_from_log", lambda s, m: False)
    status, body = read(box)
    assert status == 200 and "structured" not in body
    assert [p["question"] for p in body["parts"]] == ["Which colour? (a)", "Which sizes? (a)", "Which finish? (a)"]


# ------------------------------------------------------------------------------------------- /agent-key identity

def _check(screen, expect_q):
    key = G._expect_key(SESSION, {"question": expect_q, "context": ""})
    return G._could_have_seen(_Req(), SESSION, screen["menu"], expect_key=key)


def test_a_pick_from_the_structured_card_passes_the_identity_check(screen):
    assert _check(screen, FULL_Q) == (True, None)
    assert _check(screen, PANE_Q) == (True, None)        # a client on the old shape still passes


def test_a_pick_for_a_different_menu_is_still_refused(screen):
    assert not G._stale_tap_check_off()                 # the fixture's data dir has no off switch
    assert _check(screen, "Which layout should the OTHER page use?") == (False, "instance_mismatch")
    assert _check(screen, FULL_Q + " And one more sentence.") == (False, "instance_mismatch")


def test_without_a_structured_match_only_the_pane_question_passes(screen):
    screen["instance"] = None
    assert _check(screen, PANE_Q) == (True, None)
    assert _check(screen, FULL_Q)[0] is False


# ------------------------------------------------------------------------------------------- /agent-key note

class _KeyReq:
    def __init__(self, payload):
        self.headers = {"Authorization": "Bearer fleet-tok", "User-Agent": "OrchestraUltra/384 CFNetwork Darwin iOS"}
        self._payload, self.query, self.match_info = payload, {}, {}

    async def json(self):
        return self._payload


@pytest.fixture
def keyed(screen, monkeypatch, tmp_path):
    """The /agent-key handler on the screen above; menu_resume_note stubbed (its keys are test_menu_notes.py's)."""
    calls = {"note": [], "resolved": 0, "tmux": []}
    monkeypatch.setenv("PANE_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setenv("MENU_ANSWER_LOG", str(tmp_path / "menu-answers.jsonl"))
    monkeypatch.setattr(G, "_is_gemini_session", lambda s: False)
    monkeypatch.setattr(G, "_protected_refusal", lambda request, session: None)
    monkeypatch.setattr(G, "_tmux", lambda *a: calls["tmux"].append(a))
    calls["result"] = (True, {"attempts": 1, "note": True, "note_seen": True})

    def resume_note(session, key, note, expect_question=None):
        calls["note"].append((session, key, note, expect_question))
        return calls["result"]
    monkeypatch.setattr(G, "menu_resume_note", resume_note)

    class _Store:
        def migrate(self):
            pass

        def resolve_pending_menus_for_session(self, session):
            calls["resolved"] += 1
    monkeypatch.setattr(G, "ApprovalStore", _Store)
    return calls


def _pick(payload):
    resp = asyncio.run(G.handle_agent_key(_KeyReq({"session": SESSION, "confirm": True, **payload})))
    return resp.status, json.loads(resp.text)


NOTE = "Keep the logs short, it's for the 7am check \"only\" 👍🏽"


def test_a_pick_with_a_note_rides_the_note_replay_never_a_bare_digit(keyed, tmp_path):
    status, body = _pick({"key": "1", "note": NOTE, "expect": {"question": FULL_Q}})
    assert status == 200 and body == {"ok": True, "sent": "1", "note_len": len(NOTE), "note_seen": True}
    assert keyed["note"] == [(SESSION, "1", NOTE, PANE_Q)] and keyed["tmux"] == []
    assert keyed["resolved"] == 1
    row = json.loads((tmp_path / "menu-answers.jsonl").read_text().splitlines()[-1])
    assert row["option_n"] == "1" and row["note"] == NOTE and row["text"] is None and row["note_seen"] is True


@pytest.mark.parametrize("reason", ["unverified_focus", "no_notes_field", "notes_unsupported"])
def test_a_refused_screen_is_409_not_sent_with_nothing_typed(keyed, reason):
    from approval_resume import NOTE_NOT_SENT
    keyed["result"] = (False, {"reason": reason, "phase": 2})
    status, body = _pick({"key": "1", "note": NOTE})
    assert status == 409 and body["not_sent"] == NOTE_NOT_SENT and body["reason"] == reason
    assert keyed["resolved"] == 0


def test_a_failure_after_typing_is_not_called_not_sent(keyed):
    keyed["result"] = (False, {"reason": "unverified_submit", "phase": 4})
    status, body = _pick({"key": "1", "note": NOTE})
    assert status == 502 and "not_sent" not in body and "Look at the agent's screen" in body["error"]


@pytest.mark.parametrize("payload, err", [
    ({"key": "1", "note": "two\nlines"}, "one line"),
    ({"key": "1", "note": "   "}, "one line"),
    ({"key": "1", "note": 5}, "one line"),
    ({"key": "1", "note": "x" * 2001}, "one line"),
    ({"key": "3", "note": "hi", "text": "words"}, "not with your own words"),
    ({"key": "3", "note": "hi"}, "goes with one of the options"),        # option 3 is the write-in
])
def test_a_note_the_field_cannot_take_is_refused_before_any_key(keyed, payload, err):
    status, body = _pick(payload)
    assert status == 400 and err in body["error"]
    assert keyed["note"] == [] and keyed["tmux"] == []


def test_a_note_for_a_different_menu_is_refused_like_any_pick(keyed):
    status, body = _pick({"key": "1", "note": NOTE, "expect": {"question": "Some other question?"}})
    assert status == 409 and body["reason"] == "instance_mismatch" and keyed["note"] == []


def test_note_seen_false_is_passed_through_and_recorded(keyed, tmp_path):
    keyed["result"] = (True, {"attempts": 1, "note": True, "note_seen": False})
    status, body = _pick({"key": "1", "note": NOTE})
    assert status == 200 and body["note_seen"] is False
    # the lasting decision line says the note is unconfirmed, not that it landed
    row = json.loads((tmp_path / "menu-answers.jsonl").read_text().splitlines()[-1])
    assert row["note"] == NOTE and row["note_seen"] is False


def test_a_pick_without_a_note_records_no_note_seen(keyed, tmp_path):
    # the record itself: a pick with no note carries note_seen None, never False (False = an unconfirmed note)
    G._record_menu_answer(_KeyReq({}), SESSION, _live(), option_n="2")
    row = json.loads((tmp_path / "menu-answers.jsonl").read_text().splitlines()[-1])
    assert row["option_n"] == "2" and row["note"] is None and row["note_seen"] is None


def test_a_note_on_a_multi_select_menu_is_423_with_nothing_typed(keyed, screen):
    screen["menu"]["checkbox"] = True
    status, body = _pick({"key": "1", "note": NOTE})
    assert status == 423 and body["reason"] == "multi_select" and keyed["note"] == [] and keyed["tmux"] == []


@pytest.mark.parametrize("change", [
    lambda st: st.update(instance=None),                                        # no structured match: no notes flag
    lambda st: st["menu"].update(part_count=2),                                  # a multi-part menu
])
def test_a_note_where_no_card_would_take_one_is_409_with_nothing_typed(keyed, screen, change):
    change(screen)
    status, body = _pick({"key": "1", "note": NOTE})
    assert status == 409 and body["reason"] == "notes_unsupported" and body["not_sent"]
    assert keyed["note"] == [] and keyed["tmux"] == []


def test_a_note_on_an_option_without_a_preview_is_refused(keyed, screen):
    screen["menu"]["options"].insert(2, {"n": "3", "label": "Plain"})
    screen["menu"]["options"][3]["n"] = "4"
    status, body = _pick({"key": "3", "note": NOTE})
    assert status == 409 and body["reason"] == "notes_unsupported" and keyed["note"] == []


def test_a_note_still_needs_the_confirm_and_a_lone_surrogate_is_refused(keyed):
    resp = asyncio.run(G.handle_agent_key(_KeyReq({"session": SESSION, "key": "1", "note": NOTE})))
    assert resp.status == 428 and keyed["note"] == []
    status, body = _pick({"key": "1", "note": "half \ud800 pair"})
    assert status == 400 and keyed["note"] == []
