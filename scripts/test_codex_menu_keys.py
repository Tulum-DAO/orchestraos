"""Codex menus a PERSON may answer from a device (gm msg_7c50fed1): the hooks-review dialog (options 2, 3) and the
directory-trust dialog (options 1, 2). Review hooks (1) and the update prompt stay terminal-only.

The key contract was measured on codex-cli 0.153.4 in a lab pane: a digit for an option other than the highlighted
one selects and confirms it at once, a digit for the highlighted option does nothing, Enter confirms the highlighted
option. Every keyed answer is checked against the live screen first (no key on a mismatch, the card stays pending)
and verified by effect after (the question must leave the pane).

Real captures: fixtures/codex/{trust_prompt,hooks_review,update_prompt}_0.153.4.pane.txt.
"""
import contextlib
import copy
import importlib.util
from pathlib import Path

import pytest

import scripts.watch_gateway as G
import answer_caller as AC  # the module watch_gateway imports (not scripts.answer_caller)
from scripts import codex_menu_contract as C
from scripts import menu_bridge as BR

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("agent_status_codex_keys", HERE / "agent-status.py")
AS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(AS)

SESSION = "cx"


def menu(fx):
    lines = (HERE / "fixtures" / "codex" / f"{fx}_0.153.4.pane.txt").read_text().split("\n")
    return AS.parse_pending_menu(lines, now=0, runtime="codex")


# --- the contract (pure) --------------------------------------------------------------------

def test_the_two_proven_screens_and_only_their_allowed_options_are_answerable():
    trust, hooks, update = menu("trust_prompt"), menu("hooks_review"), menu("update_prompt")
    assert C.screen_of(trust) == "dir_trust" and C.screen_of(hooks) == "hooks_review" and C.screen_of(update) is None
    assert [n for n in "123" if C.answerable(trust, n)] == ["1", "2"]
    assert [n for n in "123" if C.answerable(hooks, n)] == ["2", "3"]
    assert [n for n in "123" if C.answerable(update, n)] == []


def test_keys_are_enter_for_the_highlighted_option_and_the_digit_for_another():
    hooks, trust = menu("hooks_review"), menu("trust_prompt")      # both highlight option 1
    assert C.keys_for(trust, "1") == ["Enter"] and C.keys_for(trust, "2") == ["2"]
    assert C.keys_for(hooks, "2") == ["2"] and C.keys_for(hooks, "3") == ["3"]
    moved = dict(copy.deepcopy(hooks), selected_n="3")
    assert C.keys_for(moved, "3") == ["Enter"] and C.keys_for(moved, "2") == ["2"]


@pytest.mark.parametrize("change", ["no_highlight", "renamed_option", "reordered", "other_question", "multipart"])
def test_any_mismatch_sends_nothing(change):
    hooks = menu("hooks_review")
    live = copy.deepcopy(hooks)
    if change == "no_highlight":
        live["selected_n"] = None
    elif change == "renamed_option":
        live["options"][2]["label"] = "Continue (hooks won't run)"
    elif change == "reordered":
        live["options"][1], live["options"][2] = live["options"][2], live["options"][1]
    elif change == "other_question":
        live["question"] = "Hooks need review 2 hooks are new or changed."
        assert C.keys_for(live, "2") == ["2"]                     # a known screen on its own...
        assert C.keys_for(live, "2", card_menu=hooks) is None      # ...but not the screen this card showed
        return
    elif change == "multipart":
        live["part_count"] = 2
    assert C.keys_for(live, "2", card_menu=hooks) is None


def test_the_card_says_what_each_option_does_and_that_no_quit_closes_the_session():
    trust, hooks = menu("trust_prompt"), menu("hooks_review")
    assert "Closes this agent's Codex session" in trust["options"][1]["detail"]
    assert "Only in the terminal" in hooks["options"][0]["detail"]
    assert not trust.get("answer_in_terminal") and not hooks.get("answer_in_terminal")
    assert menu("update_prompt")["answer_in_terminal"] is True


# --- the card ---------------------------------------------------------------------------------

@pytest.fixture
def ledger(tmp_path):
    from approval_schema import ApprovalStore
    store = ApprovalStore(db_path=str(tmp_path / "approvals.db"))
    store.migrate()
    return store


@pytest.fixture
def screen(monkeypatch):
    """The live pane: `menu` is what the detector reads now; `sent` collects every tmux key."""
    state = {"menu": None, "sent": [], "after_keys": None}

    def current(session):
        return copy.deepcopy(state["menu"])

    class _R:
        returncode = 0

    def tmux(*a):
        state["sent"].append(a)
        if a and a[0] == "send-keys":
            state["menu"] = state["after_keys"]
        return _R()

    @contextlib.contextmanager
    def held(session):
        yield True

    monkeypatch.setattr(G, "_current_menu", current)
    monkeypatch.setattr(G, "_tmux", tmux)
    monkeypatch.setattr(G, "_tmux_session_names", lambda: [SESSION])
    monkeypatch.setattr(G, "_pane_guard", held)
    monkeypatch.setattr(G, "_send_lock_held", held)
    monkeypatch.setattr(G, "MENU_COMMIT_VERIFY_WAITS_S", (0, 0))
    monkeypatch.setattr(AC, "self_caller", lambda: AC.PERSON)
    return state


def _card(ledger, fx):
    m = menu(fx)
    rid = BR.bridge_one(ledger, SESSION, m, first_seen_ts=0, now=60, state="idle")
    card = ledger.get(rid)
    assert card["status"] == "pending"
    return rid, m


@pytest.mark.parametrize("fx,n", [("hooks_review", "2"), ("hooks_review", "3"), ("trust_prompt", "1"),
                                  ("trust_prompt", "2")])
def test_a_person_answers_a_proven_screen_and_the_answer_lands(ledger, screen, fx, n):
    rid, m = _card(ledger, fx)
    payload = G._menu(ledger.get(rid))
    assert payload["codex_screen"] == C.screen_of(m) and not payload.get("answer_in_terminal")
    screen["menu"] = m
    r = G.apply_answer(ledger, rid, "option", option_n=n, fire=False, surface="phone", answered_by="operator")
    assert r["ok"] is True and r["applied"] is True and ledger.get(rid)["status"] == "answered"
    assert screen["sent"] == []                                    # recording sends nothing; the resume does
    ok, info = G.menu_resume_keypress(SESSION, n, expect_question=m["question"])
    assert ok and info["verified"] is True
    assert [a[3:] for a in screen["sent"]] == [tuple(C.keys_for(m, n))]


def test_review_hooks_stays_in_the_terminal(ledger, screen):
    rid, m = _card(ledger, "hooks_review")
    screen["menu"] = m
    r = G.apply_answer(ledger, rid, "option", option_n="1", fire=False, surface="phone", answered_by="operator")
    assert r["status"] == 423 and r["reason"] == "answer_in_terminal" and ledger.get(rid)["status"] == "pending"
    ok, info = G.menu_resume_keypress(SESSION, "1", expect_question=m["question"])
    assert not ok and info["reason"] == "answer_in_terminal" and screen["sent"] == []


@pytest.mark.parametrize("live", ["gone", "moved_highlight_unreadable", "other_screen"])
def test_a_screen_that_no_longer_matches_records_nothing_and_sends_nothing(ledger, screen, live):
    rid, m = _card(ledger, "hooks_review")
    screen["menu"] = {"gone": None, "moved_highlight_unreadable": dict(copy.deepcopy(m), selected_n=None),
                      "other_screen": menu("trust_prompt")}[live]
    r = G.apply_answer(ledger, rid, "option", option_n="3", fire=False, surface="phone", answered_by="operator")
    assert r["status"] == 423 and r["reason"] == "screen_moved"
    assert ledger.get(rid)["status"] == "pending" and screen["sent"] == []


def test_an_agent_cannot_answer_a_codex_card(ledger, screen, monkeypatch):
    rid, m = _card(ledger, "trust_prompt")
    screen["menu"] = m
    monkeypatch.setattr(AC, "self_caller", lambda: AC.Caller(("some-dev",), False, "process"))
    r = G.apply_answer(ledger, rid, "option", option_n="2", fire=False, surface="cli", answered_by="some-dev")
    assert r["status"] == 403 and r["error"] == "agent_cannot_answer_gate_card"
    assert ledger.get(rid)["status"] == "pending" and screen["sent"] == []


@pytest.mark.parametrize("fx,n", [("hooks_review", "2"), ("trust_prompt", "1")])
def test_an_agent_a_timeout_rule_handed_the_card_cannot_answer_it_either(ledger, screen, monkeypatch, fx, n):
    """A hand-off lets a supervisor answer an ordinary card for a person; a codex dialog is the person's alone."""
    rid, m = _card(ledger, fx)
    screen["menu"] = m
    monkeypatch.setattr(AC, "self_caller", lambda: AC.Caller(("some-dev",), False, "process"))
    r = G.apply_answer(ledger, rid, "option", option_n=n, fire=False, surface="cli", answered_by="some-dev",
                       handed_to="some-dev")
    assert r["status"] == 403 and r["error"] == "agent_cannot_answer_gate_card"
    assert ledger.get(rid)["status"] == "pending" and screen["sent"] == []


def test_the_resume_checks_the_screen_again_and_sends_nothing_on_a_mismatch(screen):
    m = menu("hooks_review")
    screen["menu"] = dict(copy.deepcopy(m), selected_n=None)      # changed between the answer and the resume
    ok, info = G.menu_resume_keypress(SESSION, "3", expect_question=m["question"])
    assert not ok and info["reason"] == "answer_in_terminal" and screen["sent"] == []


def test_keys_that_leave_the_question_on_screen_are_not_reported_delivered(screen):
    m = menu("hooks_review")
    screen["menu"], screen["after_keys"] = m, m                    # the key did not take
    ok, info = G.menu_resume_keypress(SESSION, "3", expect_question=m["question"])
    assert not ok and info["reason"] == "unverified_submit" and len(screen["sent"]) == 1


def test_trust_yes_is_verified_by_the_next_screen(screen):
    """Answering "Yes, continue" brings up the hooks dialog: a different question, so the trust answer took."""
    trust = menu("trust_prompt")
    screen["menu"], screen["after_keys"] = trust, menu("hooks_review")
    ok, info = G.menu_resume_keypress(SESSION, "1", expect_question=trust["question"])
    assert ok and info["sent"] == ["Enter"]


def test_the_live_screen_paths_stay_terminal_only_and_point_at_the_card():
    m = menu("hooks_review")
    assert G._terminal_only(m) is True
    assert "card" in G._terminal_only_reason(m)
    assert "not supported" in G._terminal_only_reason(menu("update_prompt"))


def test_the_screen_is_read_again_under_the_send_locks(screen, monkeypatch):
    """The first read matches; the screen changes before the locks are held: the read under the locks decides."""
    m = menu("hooks_review")
    reads = [copy.deepcopy(m), dict(copy.deepcopy(m), selected_n=None)]
    monkeypatch.setattr(G, "_current_menu", lambda session: reads.pop(0) if reads else None)
    ok, info = G.menu_resume_keypress(SESSION, "3", expect_question=m["question"])
    assert not ok and info["reason"] == "screen_moved" and screen["sent"] == []


@pytest.mark.parametrize("fx", ["hooks_review", "trust_prompt"])
def test_the_live_menu_answer_path_never_keys_a_codex_menu(screen, fx):
    """/menu-answer answers the live screen with no person check: a codex menu is answered only from its card."""
    m = menu(fx)
    screen["menu"] = m
    expect = {"question": m["question"], "options": [{"n": o["n"], "label": o["label"]} for o in m["options"]]}
    ok, info = G.menu_answer_live(SESSION, "2", expect)
    assert not ok and info["reason"] == "answer_in_terminal" and screen["sent"] == []



@pytest.mark.parametrize("moved", ["highlight_unreadable", "gone", "other_screen"])
def test_a_mismatch_found_at_the_keys_puts_the_card_back_to_pending(ledger, screen, monkeypatch, moved):
    """The answer passed apply_answer's live check and was recorded; the screen changed before the resume held
    the locks. No key is sent, and the card is pending again, not resume_failed (gate review of #890)."""
    import approval_resume as AR
    monkeypatch.setattr(AR, "_menu_transport", lambda: G)
    rid, m = _card(ledger, "hooks_review")
    screen["menu"] = m
    r = G.apply_answer(ledger, rid, "option", option_n="3", fire=False, surface="phone", answered_by="operator")
    assert r["ok"] and ledger.get(rid)["status"] == "answered"
    screen["menu"] = {"highlight_unreadable": dict(copy.deepcopy(m), selected_n=None), "gone": None,
                      "other_screen": menu("trust_prompt")}[moved]
    AR._fire_menu_resume(ledger.get(rid), ledger, live_fn=lambda: {SESSION})
    row = ledger.get(rid)
    assert row["status"] == "pending" and not row.get("option_n") and not row.get("answered_at")
    assert not row.get("resume_error") and screen["sent"] == []
    assert row["resume_attempts"] == 0                             # a fresh pending card: no watchdog escalation
    screen["menu"] = m                                             # the prompt is back: the card answers again
    r = G.apply_answer(ledger, rid, "option", option_n="3", fire=False, surface="phone", answered_by="operator")
    assert r["ok"] and r["applied"]


def test_taking_an_answer_back_needs_the_same_answer(ledger):
    rid = ledger.create(from_agent=SESSION, question="q?", worker_kind="pane")
    ledger.record_answer(rid, "approve", None, surface="phone", answered_by="operator")
    at = ledger.get(rid)["answered_at"]
    assert ledger.return_to_pending(rid, "2000-01-01T00:00:00Z") is False
    assert ledger.get(rid)["status"] == "answered"
    assert ledger.return_to_pending(rid, at) is True and ledger.get(rid)["status"] == "pending"
    assert ledger.return_to_pending(rid, at) is False              # not answered any more


def test_under_the_locks_the_screen_must_still_be_the_cards_own_question(ledger, screen, monkeypatch):
    """Same dialog, but its question is no longer the card's (it grew): containment would pass, the card check must
    not. No key, and the card is pending again (gate review of #890, under-lock check)."""
    import approval_resume as AR
    monkeypatch.setattr(AR, "_menu_transport", lambda: G)
    rid, m = _card(ledger, "hooks_review")
    screen["menu"] = m
    assert G.apply_answer(ledger, rid, "option", option_n="3", fire=False, surface="phone", answered_by="operator")["ok"]
    grown = copy.deepcopy(m)
    grown["question"] = m["question"] + " One more hook changed."
    assert C.keys_for(grown, "3") is not None                      # on its own the live screen is answerable
    screen["menu"] = grown
    AR._fire_menu_resume(ledger.get(rid), ledger, live_fn=lambda: {SESSION})
    assert ledger.get(rid)["status"] == "pending" and screen["sent"] == []


@pytest.mark.parametrize("why", ["dead", "headless"])
def test_a_codex_answer_is_never_sent_to_the_agent_as_a_message(ledger, screen, monkeypatch, why):
    """The seat's pane is gone (or is a headless supervisor) when the resume fires: a startup dialog's pick is not
    a message for the agent. Nothing is sent anywhere; the card is pending again."""
    import approval_resume as AR
    monkeypatch.setattr(AR, "_menu_transport", lambda: G)
    sent = []
    monkeypatch.setattr(AR, "_fire_menu_inject", lambda *a, **k: sent.append((a, k)))
    rid, m = _card(ledger, "trust_prompt")
    screen["menu"] = m
    assert G.apply_answer(ledger, rid, "option", option_n="2", fire=False, surface="phone", answered_by="operator")["ok"]
    if why == "headless":
        monkeypatch.setattr(AR, "_headless_session", lambda s: True)
    AR._fire_menu_resume(ledger.get(rid), ledger, live_fn=(lambda: set()) if why == "dead" else (lambda: {SESSION}))
    assert sent == [] and screen["sent"] == []
    assert ledger.get(rid)["status"] == "pending"
