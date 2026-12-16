"""A long AskUserQuestion whose question the pane shows only a slice of still gets a card with the FULL question.

The detector reads the question as the prose block above the options, at most seven rows up, and the pane top can
cut it too; then the card's question was a middle slice ("...persists across reboots; ... rollback is…"). It matched
nothing in the transcript: the dashboard showed a second "The agent is asking" card beside the real one, and the
answered-in-the-pane evidence (menu_answer_evidence) never found the answer, so the card waited out the grace.

The bridge now fills the full question from the agent's own log: the newest AskUserQuestion still waiting for its
answer whose question contains the visible slice and whose option labels are the menu's. No match: the card keeps
the visible text, marked question_partial. Synthetic text only; the store is a real ApprovalStore in tmp_path.
"""
import importlib.util
import json
import os
import sqlite3
import sys
import textwrap
import types

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import approval_resume  # noqa: E402
import menu_answer_evidence as E  # noqa: E402
import menu_bridge as mb  # noqa: E402
import watch_gateway as G  # noqa: E402  (the real gateway, before the autouse stub hides it from bridge_one)
from approval_schema import ApprovalStore  # noqa: E402

_spec = importlib.util.spec_from_file_location("agent_status_slice", os.path.join(_HERE, "agent-status.py"))
A = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(A)

SID = "00000000-0000-4000-8000-00000000a5c1"
SESSION = "builder-slice"
ASKED = "2026-01-01T00:00:00Z"
ANSWERED = "2026-01-01T00:02:00Z"
CREATED = "2026-01-01T00:01:00+00:00"

FULL_Q = (
    "Move the nightly backup window to 02:00 so it stops colliding with the report build, and let the checker "
    "act on a miss? (card apr_synthetic) · Decide by 21:00 · If no answer: nothing changes, the collision "
    "continues. Approve = one scheduler entry moves the backup job to 02:00, live, no restart, no data touched, "
    "survives a reboot; the report build keeps its slot and its priority inside the window; the checker retries "
    "a missed run once (never twice) and tells the owning seat. Trial on a scratch volume first; rollback is the "
    "same entry with the old time; arms only after tonight's release. Trade-off: the first backup after the move "
    "runs a little longer. Caveat: if the scheduler refuses the change, one command from you."
)
OPTIONS = [("Approve (Recommended)", "Trial, then move the window after the release"),
           ("Approve, later window", "Same plan at 03:00 instead of 02:00"),
           ("Deny", "Keep the current window; nothing changes")]
LABELS = [o[0] for o in OPTIONS]


@pytest.fixture(autouse=True)
def _hermetic(tmp_path, monkeypatch):
    monkeypatch.setenv("MENU_RECONCILE_LOG_PATH", str(tmp_path / "menu-reconcile.log"))
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    (tmp_path / "registry.json").write_text(json.dumps({"agents": {
        SESSION: {"runtime": "claude", "session_id": SID, "tmux_session": SESSION, "generation": 3}}}))
    monkeypatch.setattr(E, "CLAUDE_PROJECTS", str(tmp_path / "projects"))
    # input_kind stamping is watch_gateway's; not under test here (same stub as test_menu_bridge_instance)
    monkeypatch.setitem(sys.modules, "watch_gateway", types.SimpleNamespace(stamp_input_kinds=lambda p: p))


@pytest.fixture
def store(tmp_path):
    s = ApprovalStore(db_path=str(tmp_path / "approvals.db"))
    s.migrate()
    return s


# ---------------- the pane, as Claude Code draws an AskUserQuestion ----------------
def _pane(question, header="Backups", width=78, top_cut=0, rows=None):
    """A rendered single-question AskUserQuestion (shape of fixtures/claude-2.1.295/askuserquestion.pane.txt).
    top_cut: the pane's top edge falls this many rows into the question (its head scrolled off)."""
    q_lines = textwrap.wrap(question, width)
    head = ["", "⎿ some earlier output", "", "─" * 80, f" ☐ {header}", ""]
    body = head + q_lines + [""]
    if top_cut:
        body = q_lines[top_cut:] + [""]
    opts = []
    for i, (label, detail) in enumerate(OPTIONS, 1):
        opts.append(("❯ " if i == 1 else "  ") + f"{i}. {label}")
        opts.append(f"     {detail}")
    tail = opts + [f"  {len(OPTIONS) + 1}. Type something.", "─" * 80,
                   f"  {len(OPTIONS) + 2}. Chat about this", "",
                   "Enter to select · ↑/↓ to navigate · Esc to cancel"]
    lines = body + tail
    return lines + [""] * max(0, (rows or 0) - len(lines))


def _capture(lines):
    cap = A.parse_pending_menu([ln.rstrip() for ln in lines], now=1_000.0, raw_lines=lines)
    assert cap is not None and [o["label"] for o in cap["options"]][:3] == LABELS
    return cap


# ---------------- the agent's log ----------------
def _ask(tid, question=FULL_Q, labels=LABELS, ts=ASKED):
    return {"type": "assistant", "timestamp": ts, "message": {"content": [
        {"type": "tool_use", "id": tid, "name": "AskUserQuestion",
         "input": {"questions": [{"question": question, "header": "Backups", "multiSelect": False,
                                  "options": [{"label": lb, "description": "d"} for lb in labels]}]}}]}}


def _result(tid, ts=ANSWERED):
    return {"type": "user", "timestamp": ts, "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": "User has answered: Approve (Recommended)"}]}}


def _log(tmp_path, *records):
    d = tmp_path / "projects" / "-home-x-repo"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{SID}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))


def _bridge(store, cap):
    return mb.bridge_one(store, SESSION, cap, first_seen_ts=0.0, now=100.0, state="working", debounce_s=0.0)


def _rows(store):
    with sqlite3.connect(store.db_path) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute("SELECT * FROM approval_requests WHERE kind='menu'")]


SLICES = {"too_tall_for_the_walk": dict(), "pane_top_cut": dict(top_cut=7)}


# ---------------- (a) the full question from the log ----------------
@pytest.mark.parametrize("shape", sorted(SLICES))
def test_a_sliced_question_is_filled_from_the_pending_ask(store, tmp_path, shape):
    cap = _capture(_pane(FULL_Q, **SLICES[shape]))
    norm = lambda s: " ".join(s.replace("…", " ").split())  # noqa: E731
    assert norm(cap["question"]) in FULL_Q and norm(cap["question"]) != FULL_Q   # the detector saw a slice
    assert not FULL_Q.startswith(norm(cap["question"])[:40])                      # ...from the middle
    _log(tmp_path, _ask("t-old", question="An older question?", labels=["Yes", "No"]), _result("t-old"),
         _ask("t1"))
    rid = _bridge(store, cap)
    rows = _rows(store)
    assert len(rows) == 1 and rows[0]["id"] == rid
    menu = json.loads(rows[0]["menu"])
    assert menu["question"] == FULL_Q
    assert rows[0]["question"] == FULL_Q
    assert [p["question"] for p in menu["parts"]] == [FULL_Q]
    assert not menu.get("question_partial")
    assert menu["question_visible"] == cap["question"]          # what the pane showed: the answer path's check
    assert [o["label"] for o in menu["options"]][:3] == LABELS


def test_the_identity_stays_the_visible_capture_so_every_tick_dedups(store, tmp_path):
    cap = _capture(_pane(FULL_Q))
    _log(tmp_path, _ask("t1"))
    rid = _bridge(store, cap)
    assert _rows(store)[0]["op_key"] == mb.core.menu_op_key(SESSION, cap["question"], cap.get("context") or "")
    assert _bridge(store, dict(cap)) == rid and len(_rows(store)) == 1


# ---------------- (b) no match: keep the card, mark the slice ----------------
def _shown(cap):
    """The card's text when the log has no fill: the whole question the pane showed (never the 200-char cut)."""
    return cap.get("question_full") or cap["question"]


@pytest.mark.parametrize("records", [
    (),                                                                   # no log at all
    (_ask("t1", question="Something else entirely, with other words?"),),  # no ask contains the slice
    (_ask("t1", labels=["Yes", "No", "Later"]),),                         # same words, other options
    (_ask("t1"), _result("t1")),                                          # that ask was already answered
])
def test_no_matching_pending_ask_keeps_the_visible_text_marked_partial(store, tmp_path, records):
    cap = _capture(_pane(FULL_Q))
    if records:
        _log(tmp_path, *records)
    rid = _bridge(store, cap)
    assert rid is not None                                    # never suppressed
    rows = _rows(store)
    assert len(rows) == 1
    menu = json.loads(rows[0]["menu"])
    # No fill from the log: the card shows the whole question the PANE showed (question_full, past the 200-char
    # card cap; gm msg_58acf8fd: never an ellipsis), and every live-pane check reads the capture (question_visible).
    assert menu["question"] == _shown(cap) and menu["question_visible"] == cap["question"]
    assert menu["question_partial"] is True


def test_a_broken_log_reader_falls_back_to_the_visible_text(store, tmp_path, monkeypatch):
    cap = _capture(_pane(FULL_Q))
    _log(tmp_path, _ask("t1"))

    def boom(*a, **k):
        raise RuntimeError("unreadable")
    monkeypatch.setattr(E, "pending_question", boom, raising=False)
    monkeypatch.setattr(E, "session_log", boom)
    assert _bridge(store, cap) is not None
    menu = json.loads(_rows(store)[0]["menu"])
    assert menu["question"] == _shown(cap) and menu["question_partial"] is True


def test_no_fill_when_the_answer_path_would_not_see_the_slice_in_it(store, tmp_path):
    """A long token hard-broken across rows reads with a space on screen; the log lookup ignores whitespace, but the
    gateway's answer check (watch_gateway._menu_matches) only collapses it. A fill it could not match would turn an
    answer from the card into menu_gone, so the card keeps the visible text."""
    cap = _capture(_pane(FULL_Q))
    assert "survives a reboot" in cap["question"]
    cap = dict(cap, question=cap["question"].replace("survives a reboot", "survi ves a reboot"))   # a broken token
    _log(tmp_path, _ask("t1"))
    assert E.pending_question(SID, cap["question"], LABELS) == FULL_Q       # the log lookup finds it...
    _bridge(store, cap)
    menu = json.loads(_rows(store)[0]["menu"])
    assert menu["question"] == _shown(cap) and menu["question_partial"] is True   # ...the bridge keeps the pane's text
    assert menu["question_visible"] == cap["question"]


# ---------------- (c) a question fully on screen is untouched ----------------
def test_a_short_question_on_screen_is_unchanged_and_reads_no_log(store, tmp_path, monkeypatch):
    short = "Move the nightly backup window to 02:00?"
    cap = _capture(_pane(short))
    assert cap["question"] == short and not cap.get("question_partial")
    _log(tmp_path, _ask("t1", question=short + " With more words the pane never showed."))
    reads = []
    monkeypatch.setattr(E, "session_log", lambda *a, **k: reads.append(a) or None)
    _bridge(store, cap)
    menu = json.loads(_rows(store)[0]["menu"])
    assert menu["question"] == short and "question_partial" not in menu
    assert reads == []


# ---------------- (d) the answer in the pane clears the card at once ----------------
def test_the_answer_in_the_pane_resolves_the_filled_card(store, tmp_path):
    cap = _capture(_pane(FULL_Q))
    _log(tmp_path, _ask("t1"))
    rid = _bridge(store, cap)
    row = _rows(store)[0]
    assert row["provider_session_id"] == SID
    with sqlite3.connect(store.db_path) as c:
        c.execute("UPDATE approval_requests SET created_at=? WHERE id=?", [CREATED, rid])
    _log(tmp_path, _ask("t1"), _result("t1"))                 # the operator answered in the pane
    op_key = row["op_key"]
    done = mb.reconcile_orphans(store, {op_key}, set(), now=1_000_000.0, grace_ticks=3, grace_s=180,
                                scanned_sessions={SESSION})
    assert done == [op_key]                                   # first tick, no grace
    got = store.get(rid)
    assert got["status"] == "resolved_elsewhere" and got["answered_at"] == ANSWERED


# ---------------- the detector marks a slice ----------------
def test_the_detector_marks_a_question_cut_by_the_walk_or_the_pane_top():
    assert _capture(_pane(FULL_Q)).get("question_partial") is True
    assert _capture(_pane(FULL_Q, top_cut=7)).get("question_partial") is True
    assert not _capture(_pane("Move the nightly backup window to 02:00?")).get("question_partial")


# ---------------- the log lookup ----------------
def test_pending_question_needs_the_slice_and_the_labels(tmp_path):
    _log(tmp_path, _ask("t1"))
    sl = "survives a reboot; the report build keeps its slot and its priority inside the window; the checker…"
    assert E.pending_question(SID, sl, LABELS + ["Type something.", "Chat about this"]) == FULL_Q
    assert E.pending_question(SID, "survives a\nreboot;   the report build", LABELS) == FULL_Q   # re-wrapped
    assert E.pending_question(SID, sl, ["Yes", "No"]) is None
    assert E.pending_question(SID, "words the question never had", LABELS) is None
    assert E.pending_question(SID, "…", LABELS) is None
    assert E.pending_question("../*", sl, LABELS) is None


def test_pending_question_takes_the_newest_unanswered_ask(tmp_path):
    older = FULL_Q.replace("02:00", "01:00")
    _log(tmp_path, _ask("t1", question=older), _ask("t2"), _result("t2"))
    assert E.pending_question(SID, "survives a reboot; the report build", LABELS) == older
    _log(tmp_path, _ask("t1", question=older), _result("t1"), _ask("t2"))
    assert E.pending_question(SID, "survives a reboot; the report build", LABELS) == FULL_Q


def test_pending_question_needs_a_slice_of_some_length(tmp_path):
    _log(tmp_path, _ask("t1"))
    assert E.pending_question(SID, "survives a reboot", LABELS) is None        # 15 chars: too little to pin a question
    assert E.pending_question(SID, "survives a reboot; the report", LABELS) == FULL_Q


# ---------------- the card's answer path checks the pane against what the pane showed ----------------
# Q2 is a short later question whose words all sit in the HEAD of the long Q1 (off screen when Q1 was carded).
Q2 = "Move the nightly backup window to 02:00 so it stops colliding with the report build"
assert Q2 in FULL_Q


def _filled_card(store, tmp_path):
    cap = _capture(_pane(FULL_Q))
    _log(tmp_path, _ask("t1"))
    rid = _bridge(store, cap)
    menu = json.loads(_rows(store)[0]["menu"])
    assert menu["question"] == FULL_Q
    assert Q2 not in " ".join(cap["question"].split())
    return rid, cap


def _live(question):
    return {"kind": "options", "question": question, "menu_family": "claude",
            "options": [{"n": str(i), "label": lb} for i, lb in enumerate(LABELS, 1)]}


@pytest.fixture
def pane(monkeypatch):
    """The gateway's pane seams: what the pane shows now, and every key sent to it."""
    st = {"menu": None, "keys": []}

    def tmux(*args, **kw):
        if args and args[0] == "send-keys":
            st["keys"].append(args)
            st["menu"] = None                                  # an answer closes the menu
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(G, "_tmux", tmux)
    monkeypatch.setattr(G, "_current_menu", lambda s: st["menu"])
    monkeypatch.setattr(G, "_tmux_session_names", lambda: [SESSION])
    monkeypatch.setattr(G, "_is_gemini_session", lambda s: False)
    monkeypatch.setattr(G, "_is_codex_session", lambda s: False)
    monkeypatch.setattr(G, "_pane_readable", lambda s: "ok")
    monkeypatch.setattr(G, "MENU_COMMIT_VERIFY_WAITS_S", (0,))
    monkeypatch.setattr(approval_resume, "_menu_transport", lambda: G)
    monkeypatch.setattr(approval_resume, "_session_is_live", lambda session, live_fn=None: True)
    monkeypatch.setattr(approval_resume, "_headless_session", lambda s: False)
    return st


def _answer(store, rid):
    store.record_answer(rid, "option", None, option_n="1")
    approval_resume._fire_menu_resume(store.get(rid), store, msg_send=lambda *a, **k: None,
                                      resolve=lambda a: (None, "test"), inject=lambda *a, **k: (False, {}))


def test_a_tap_on_a_filled_card_never_lands_on_a_short_question_its_full_text_contains(store, tmp_path, pane):
    rid, cap = _filled_card(store, tmp_path)
    pane["menu"] = _live(Q2)                                   # Q1 is gone; Q2 is on screen now
    _answer(store, rid)
    assert pane["keys"] == []                                  # nothing pressed on Q2


def test_a_tap_on_a_filled_card_still_answers_its_own_menu(store, tmp_path, pane):
    rid, cap = _filled_card(store, tmp_path)
    pane["menu"] = _live(cap["question"])                      # control: Q1 still on screen
    _answer(store, rid)
    assert [k[-2:] for k in pane["keys"]] == [("1", "Enter")]
    assert store.get(rid)["status"] == "resumed"


def test_discard_and_the_multi_part_anchor_read_the_visible_question(store, tmp_path, pane):
    rid, cap = _filled_card(store, tmp_path)
    row = store.get(rid)
    pane["menu"] = _live(Q2)
    assert G._on_screen_menu(row) == "off"
    pane["menu"] = _live(cap["question"])
    assert G._on_screen_menu(row) == "on"
    assert G._anchor_expect_questions(row) == {0: cap["question"]}


# ---------------- a hydrate walk keeps the fill ----------------
def _walked(p0_question):
    opts = [{"n": str(i), "label": lb} for i, lb in enumerate(LABELS, 1)]
    return {"walk_complete": True, "part_count": 2,
            "parts": [{"index": 0, "question": p0_question, "select": "single", "options": opts},
                      {"index": 1, "question": "Which day?", "select": "single", "options": opts}]}


def test_a_hydrate_walk_keeps_the_full_question(store, tmp_path):
    rid, cap = _filled_card(store, tmp_path)
    assert store.hydrate_menu(SESSION, _walked(cap["question"])) == 1
    menu = json.loads(store.get(rid)["menu"])
    assert menu["question"] == FULL_Q and menu["question_visible"] == cap["question"]
    assert not menu.get("question_partial")
    assert [p["question"] for p in menu["parts"]] == [FULL_Q, "Which day?"]
    assert menu["parts"][0]["question_visible"] == cap["question"]


def test_a_hydrate_walk_of_another_question_takes_the_walked_text(store, tmp_path):
    rid, cap = _filled_card(store, tmp_path)
    assert store.hydrate_menu(SESSION, _walked("A different question altogether?")) == 1
    menu = json.loads(store.get(rid)["menu"])
    assert menu["question"] == "A different question altogether?" and "question_visible" not in menu


def test_a_hydrate_walk_of_a_short_question_inside_the_full_text_takes_the_walked_text(store, tmp_path):
    """The walk is checked against what the pane showed, not the full text: Q2's words sit in Q1's head."""
    rid, cap = _filled_card(store, tmp_path)
    assert store.hydrate_menu(SESSION, _walked(Q2)) == 1
    menu = json.loads(store.get(rid)["menu"])
    assert menu["question"] == Q2 and "question_visible" not in menu
    assert menu["parts"][0]["question"] == Q2


# ---------------- a card already made is not re-filled every tick ----------------
def test_an_existing_card_skips_the_log_read(store, tmp_path, monkeypatch):
    cap = _capture(_pane(FULL_Q))
    _log(tmp_path, _ask("t1"))
    calls = []
    real = E.pending_question
    monkeypatch.setattr(E, "pending_question", lambda *a, **k: calls.append(a) or real(*a, **k))
    rid = _bridge(store, cap)
    assert _bridge(store, dict(cap)) == rid
    assert len(calls) == 1


def test_history_names_the_slice_a_filled_card_showed(store, tmp_path, pane, monkeypatch):
    """The phone pairs a live menu with its card by question text and guards twins against GET /history (ios-watch-dev
    msg_e679dcc9). After a fill, /history's question is the full text; question_visible is what the pane showed."""
    import asyncio
    rid, cap = _filled_card(store, tmp_path)
    pane["menu"] = _live(cap["question"])
    _answer(store, rid)
    monkeypatch.setattr(G, "ApprovalStore", lambda: store)
    monkeypatch.setattr(G, "gateway_token", lambda: "tok")

    class R:
        headers = {"Authorization": "Bearer tok"}; query = {}; match_info = {}
        method = "GET"; path = "/history"; remote = "127.0.0.1"
    hist = {h["id"]: h for h in json.loads(asyncio.run(G.handle_history(R())).text)["history"]}
    assert hist[rid]["question"] == FULL_Q
    assert hist[rid]["question_visible"] == cap["question"]
