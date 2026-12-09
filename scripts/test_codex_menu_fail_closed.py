"""FAIL CLOSED: a Codex menu is never answered from a device (gm msg_325ca9bf, PR 2).

Codex draws its menu cursor as '›' (U+203A). The detector only knew Claude's '❯' and agy's '>', so a
Codex menu produced no pending_menu at all, and the gateway's fallback imported a codex_menu_parser
module this repo never shipped, inside a bare `except: pass`: it silently did nothing. Codex seats run
`--yolo`, so they raise no command-approval prompts; the menus they can still meet have no answer
contract proven on the real CLI. So: the detector SEES a codex menu (real captures below) and marks it
answer-in-terminal; every gateway answer path refuses it with zero keys.

CARD YES, KEYS NO (gm msg_6a89cd64, Shaw: every in-agent menu is a card): the bridge files a codex menu as a card
that shows what the seat is asking and its options, flagged answer_in_terminal with the gateway's sentence, so the
surfaces draw no answer buttons; an answer sent to that card anyway is refused before anything is recorded.

Real captures (codex-cli 0.153.4): fixtures/codex/trust_prompt_0.153.4.pane.txt,
fixtures/codex/update_prompt_0.153.4.pane.txt (gate container), fixtures/codex/hooks_review_0.153.4.pane.*
(the startup "Hooks need review" dialog, a lab pane).
"""
import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

import scripts.watch_gateway as G
from scripts import menu_bridge as BR
from scripts import menu_bridge_core as MB

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("agent_status_codex_menu", HERE / "agent-status.py")
AS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(AS)


def lines(name):
    return (HERE / "fixtures" / "codex" / f"{name}_0.153.4.pane.txt").read_text().split("\n")


# --- the detector ---------------------------------------------------------------------------

@pytest.mark.parametrize("fx,labels,kind,screen", [
    ("trust_prompt", ["Yes, continue", "No, quit"], "yes_no", "dir_trust"),
    ("update_prompt", ["Update now (runs `npm install -g @openai/codex`)", "Skip", "Skip until next version"], "options",
     None),
    ("hooks_review", ["Review hooks", "Trust all and continue", "Continue without trusting (hooks won't run)"],
     "options", "hooks_review"),
])
def test_a_real_codex_menu_is_seen_and_marked(fx, labels, kind, screen):
    """Every codex menu is seen. A screen with a proven key contract is stamped with it; any other stays
    answer-in-terminal (the update prompt: its option 1 runs npm install -g)."""
    m = AS.parse_pending_menu(lines(fx), now=0, runtime="codex")
    assert m is not None, "a codex menu must be visible on the surfaces, not silently absent"
    assert [o["label"] for o in m["options"]] == labels and m["kind"] == kind
    assert m["selected_n"] == "1" and m["menu_family"] == "codex"
    assert m.get("codex_screen") == screen
    assert (m.get("answer_in_terminal") is True) == (screen is None)


@pytest.mark.parametrize("fx", ["trust_prompt", "update_prompt"])
@pytest.mark.parametrize("rt", ["claude", "gemini"])
def test_other_runtimes_parse_exactly_as_before(fx, rt):
    """The '›' normalisation is codex-only: on any other KNOWN runtime these screens parse as they did."""
    assert AS.parse_pending_menu(lines(fx), now=0, runtime=rt) is None


@pytest.mark.parametrize("rt", ["claude", "gemini"])
def test_a_known_runtime_is_never_overridden_by_the_codex_cursor(rt):
    m = AS.parse_pending_menu(lines("hooks_review"), now=0, runtime=rt)
    assert not (m or {}).get("menu_family") and not (m or {}).get("answer_in_terminal")


@pytest.mark.parametrize("fx,labels", [
    ("trust_prompt", ["Yes, continue", "No, quit"]),
    ("update_prompt", ["Update now (runs `npm install -g @openai/codex`)", "Skip", "Skip until next version"]),
    ("hooks_review", ["Review hooks", "Trust all and continue", "Continue without trusting (hooks won't run)"]),
])
def test_an_unknown_runtime_showing_the_codex_cursor_reads_a_codex_menu(fx, labels):
    """Runtime unknown (process detection failed): the '›' cursor makes it a codex menu with every option, never a
    claude menu with option 1 eaten into the question that a device could answer with claude keys (gm msg_93f757f7)."""
    m = AS.parse_pending_menu(lines(fx), now=0, runtime=None)
    assert [o["label"] for o in m["options"]] == labels
    assert m["menu_family"] == "codex" and (m.get("answer_in_terminal") is True or m.get("codex_screen"))
    assert G._terminal_only(m) is True and G._menu_card_key(SESSION, m) is not None


def test_control_an_unknown_runtime_claude_menu_is_unchanged():
    screen = ["", " Which one?", "", "\u276f 1. A", "  2. B", "", " Enter to select \u00b7 Esc to cancel"]
    m = AS.parse_pending_menu(screen, now=0, runtime=None)
    assert m and m.get("menu_family") != "codex" and not m.get("answer_in_terminal")
    assert [o["label"] for o in m["options"]] == ["A", "B"]


def test_parse_status_hands_the_runtime_to_the_menu_parser():
    raw = "\n".join(lines("trust_prompt"))
    assert AS.parse_status(raw, runtime="claude")["pending_menu"] is None
    for rt in ("codex", None):
        m = AS.parse_status(raw, runtime=rt)["pending_menu"]
        assert m and m["menu_family"] == "codex"


# --- the bridge -----------------------------------------------------------------------------

class _Store:
    def __init__(self):
        self.created = []

    def create(self, **kw):
        self.created.append(kw)
        return f"apr_{len(self.created)}"


@pytest.mark.parametrize("fx", ["update_prompt"])
def test_a_codex_menu_becomes_a_card_no_device_can_answer(fx):
    """Card yes: every real codex dialog is filed, with its question and every option, flagged answer-in-terminal
    with the gateway's own sentence (the surfaces show it in place of answer buttons)."""
    m = AS.parse_pending_menu(lines(fx), now=0, runtime="codex")
    assert MB.should_bridge("idle", m, first_seen_ts=0, now=60) is True
    store = _Store()
    assert BR.bridge_one(store, SESSION, m, first_seen_ts=0, now=60, state="idle") == "apr_1"
    row = store.created[0]
    assert row["kind"] == "menu" and row["question"] == m["question"]
    assert row["options"] == [o["label"] for o in m["options"]]
    card = row["menu"]
    assert card["answer_in_terminal"] is True and card["menu_family"] == "codex"
    assert "Codex" in card["answer_in_terminal_reason"] and "terminal" in card["answer_in_terminal_reason"]
    assert row["op_key"] == G._menu_card_key(SESSION, m)


def test_control_a_claude_menu_card_carries_no_terminal_flag():
    m = {"kind": "options", "question": "Which?", "options": [{"n": "1", "label": "A"}, {"n": "2", "label": "B"}]}
    store = _Store()
    assert BR.bridge_one(store, SESSION, m, first_seen_ts=0, now=60, state="idle") == "apr_1"
    card = store.created[0]["menu"]
    assert not {"answer_in_terminal", "answer_in_terminal_reason", "menu_family"} & set(card)


@pytest.fixture
def ledger(tmp_path):
    from approval_schema import ApprovalStore
    store = ApprovalStore(db_path=str(tmp_path / "approvals.db"))
    store.migrate()
    return store


def _file(store, menu):
    rid = BR.bridge_one(store, SESSION, menu, first_seen_ts=0, now=60, state="idle")
    assert rid and store.get(rid)["status"] == "pending"
    return rid


@pytest.mark.parametrize("fx", ["update_prompt"])
def test_keys_no_an_answer_to_a_codex_card_is_refused_and_records_nothing(ledger, fx):
    """Keys no: a pick sent to the card anyway (a client that does not read the flag, a stale tap) is refused before
    any state changes; the card stays pending while the prompt waits on the seat's screen. 423, never 409 (the web
    reads 409 as "already answered")."""
    rid = _file(ledger, AS.parse_pending_menu(lines(fx), now=0, runtime="codex"))
    r = G.apply_answer(ledger, rid, "option", option_n="1", fire=True, surface="phone", answered_by="operator")
    assert r["ok"] is False and r["status"] == 423 and r["reason"] == "answer_in_terminal"
    assert "Codex" in r["error"] and "terminal" in r["error"]
    assert "resume_row" not in r
    row = ledger.get(rid)
    assert row["status"] == "pending" and not row.get("option_n") and not row.get("answered_at")


def test_control_a_claude_menu_card_still_takes_an_answer(ledger):
    rid = _file(ledger, {"kind": "options", "question": "Which?",
                         "options": [{"n": "1", "label": "A"}, {"n": "2", "label": "B"}]})
    r = G.apply_answer(ledger, rid, "option", option_n="1", fire=False, surface="phone", answered_by="operator")
    assert r["ok"] is True and r["applied"] is True and ledger.get(rid)["status"] == "answered"


def test_control_a_claude_options_menu_still_bridges():
    m = {"kind": "options", "question": "Which?", "options": [{"n": "1", "label": "A"}, {"n": "2", "label": "B"}]}
    assert MB.should_bridge("idle", m, first_seen_ts=0, now=60) is True


# --- the gateway ----------------------------------------------------------------------------

SESSION = "cx"
UA = "OrchestraOS/269 CFNetwork Darwin iOS"


class _Req:
    def __init__(self, payload=None):
        self.headers = {"Authorization": "Bearer fleet-tok", "User-Agent": UA}
        self._payload = payload or {}
        self.query = {}
        self.match_info = {"session": SESSION}

    async def json(self):
        return self._payload


@pytest.fixture
def screen(monkeypatch, tmp_path):
    state = {"menu": AS.parse_pending_menu(lines("update_prompt"), now=0, runtime="codex"), "sent": []}

    class _AS:
        def get_agent_status(self, session):
            return {"pending_menu": state["menu"], "state": "waiting"}

    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    monkeypatch.setenv("PERM_RESPOND_ARMED", "1")
    monkeypatch.setattr(G, "gateway_token", lambda: "fleet-tok")
    monkeypatch.setattr(G, "_PERM_INSTANCE_LEDGER", str(tmp_path / "ledger.json"), raising=False)
    monkeypatch.setattr(G, "_agent_status", lambda: _AS())
    monkeypatch.setattr(G, "_tmux_session_names", lambda: [SESSION])
    monkeypatch.setattr(G, "_is_gemini_session", lambda s: False)
    monkeypatch.setattr(G, "_is_codex_session", lambda s: True)
    monkeypatch.setattr(G, "_protected_refusal", lambda request, session: None)

    class _R:
        returncode = 0

    monkeypatch.setattr(G, "_tmux", lambda *a: state["sent"].append(a) or _R())
    monkeypatch.setattr(G, "_SERVED", G._OrderedDict())
    return state


def _post(payload):
    resp = asyncio.run(G.handle_agent_key(_Req({"session": SESSION, "confirm": True, **payload})))
    return resp.status, json.loads(resp.text)


def test_a_digit_on_a_codex_menu_is_refused_with_zero_keys(screen):
    status, body = _post({"key": "1"})          # "1" here is "Update now": the worst possible key
    assert status == 409 and body["reason"] == "answer_in_terminal"
    assert "Codex" in body["error"] and "terminal" in body["error"]
    assert screen["sent"] == []


def test_the_ledger_answer_paths_refuse_a_codex_menu_with_zero_keys(screen):
    ok, info = G.menu_resume_keypress(SESSION, "1")
    assert ok is False and info["reason"] == "answer_in_terminal"
    ok, info = G.menu_resume_free_text(SESSION, "1", "anything")
    assert ok is False and info["reason"] == "answer_in_terminal"
    assert screen["sent"] == []


@pytest.mark.parametrize("fx", ["trust_prompt", "update_prompt", "hooks_review"])
def test_an_armed_batch_submit_refuses_a_codex_menu_with_zero_keys(fx):
    """/agent-key submit -> durable_first_batch_submit -> menu_batch_submit(armed=True) whenever a
    pending row exists for the session; a STALE row (written before the seat ran codex, or by a
    non-bridge writer) would otherwise be replayed as digits onto the codex screen, with only the
    per-part question match in the way (orchestraos-builder review of #397). The row here even
    carries the codex screen's own question, so that match would pass."""
    menu = AS.parse_pending_menu(lines(fx), now=0, runtime="codex")
    sent = []
    ok, info = G.menu_batch_submit(
        SESSION, answers=[{"part": 0, "ns": ["1"]}], armed=True,
        read_fn=lambda: menu, key_fn=lambda k: sent.append(("key", k)) or True,
        type_fn=lambda t: sent.append(("type", t)) or True, settle_s=0,
        expect_questions={0: menu.get("question")})
    assert ok is False and info["reason"] == "answer_in_terminal"
    assert sent == []


@pytest.mark.parametrize("fx", ["trust_prompt", "update_prompt", "hooks_review"])
def test_an_armed_single_submit_refuses_a_codex_menu_with_zero_keys(fx):
    menu = AS.parse_pending_menu(lines(fx), now=0, runtime="codex")
    sent = []
    ok, info = G.menu_submit(SESSION, dry_run=False, read_fn=lambda: menu,
                             key_fn=lambda k: sent.append(k) or True, settle_s=0)
    assert ok is False and info["reason"] == "answer_in_terminal"
    assert sent == []


def test_control_a_claude_menu_still_reaches_the_batch_replay():
    """The codex refusal must not catch a claude menu: the same call on a claude-family menu goes on
    to the AUQ replay (here it presses, so the refusal is codex-only, not a blanket stop)."""
    menu = {"kind": "options", "question": "Which?", "context": None, "part_count": 1,
            "options": [{"n": "1", "label": "A"}, {"n": "2", "label": "B"}]}
    sent = []
    ok, info = G.menu_batch_submit(
        SESSION, answers=[{"part": 0, "ns": ["1"]}], armed=True, read_fn=lambda: menu,
        key_fn=lambda k: sent.append(k) or True, type_fn=lambda t: True, settle_s=0)
    assert info.get("reason") != "answer_in_terminal"
    assert sent, "a claude menu must still be replayed"


def test_every_codex_menu_kind_is_terminal_only():
    for fx in ("trust_prompt", "update_prompt", "hooks_review"):
        m = AS.parse_pending_menu(lines(fx), now=0, runtime="codex")
        assert G._terminal_only(m) is True
        assert "Codex" in G._terminal_only_reason(m)


def test_control_a_claude_menu_is_not_terminal_only():
    assert G._terminal_only({"kind": "options", "question": "Which?", "context": None,
                             "options": [{"n": "1", "label": "A"}]}) is False


def test_the_gateway_no_longer_imports_a_module_it_never_shipped():
    src = (HERE / "watch_gateway.py").read_text()
    assert "codex_menu_parser" not in src.replace("imported a codex_menu_parser module", "")
