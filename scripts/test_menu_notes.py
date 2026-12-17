"""A pick WITH a note on a Claude Code preview menu (gm msg_026faa50: the notes box, after a lab proof of the keys).

Measured on 2.1.284 (fixtures/claude-2.1.284/auq_notes_*.pane.txt): an option with a preview offers a notes field;
arrows move the cursor (a digit would submit with no note), `n` opens the field, the note is typed literally and Enter
submits the pick with it (the agent's tool result carries annotations[question].notes).

Covered here: the card stamps `notes` only where the CLI offers it; the answer is accepted only on such an option and
only as one line; the resume sends exactly arrows, n, the note, Enter and verifies each step, pressing no Enter when
the field did not open or the note is not on screen. Every tmux seam is faked; nothing touches a live pane.
"""
import contextlib
import importlib.util
import os
import sys
import time
import types

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import approval_resume  # noqa: E402
import menu_structured as S  # noqa: E402
import watch_gateway as G  # noqa: E402
from approval_schema import ApprovalStore  # noqa: E402

_spec = importlib.util.spec_from_file_location("agent_status_for_notes", os.path.join(_HERE, "agent-status.py"))
_AS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_AS)

FIX = os.path.join(_HERE, "fixtures", "claude-2.1.284")
NOTE = "LAB note: darker, please"
QUESTION = "LAB notes test: which color?"


def _fixture(name):
    with open(os.path.join(FIX, f"auq_notes_{name}.pane.txt"), encoding="utf-8") as f:
        return f.read()


# ---------------- the screen readers, on the real lab screens ----------------
def test_the_notes_field_reads_closed_open_and_typed_on_the_real_screens():
    closed, opened, typed = _fixture("closed"), _fixture("open"), _fixture("typed")
    assert G._notes_field_open(closed) is False               # "Notes: press n to add notes" = not open yet
    assert G._notes_field_open(opened) is True
    assert G._notes_field_open(typed) is True
    assert G._note_on_screen(typed, NOTE) is True
    assert G._note_on_screen(opened, NOTE) is False           # the placeholder is not the note
    assert G._note_on_screen(closed, NOTE) is False
    assert G._notes_line(typed) == NOTE


# ---------------- the card: notes only where the CLI offers them ----------------
def _q(*opts):
    return {"question": QUESTION, "header": "LAB color", "multiSelect": False, "options": list(opts)}


def _screen_menu():
    return _AS.parse_pending_menu(_fixture("closed").splitlines())


def test_a_single_question_stamps_notes_on_the_options_with_a_preview_only():
    menu = _screen_menu()
    menu["parts"] = [{"index": 0, "question": menu["question"], "options": [dict(o) for o in menu["options"]]}]
    took = S.overlay(menu, [_q({"label": "Red", "description": "the red one", "preview": "RED\nbox"},
                               {"label": "Blue", "description": "the blue one"})])
    assert took is True
    for holder in (menu, menu["parts"][0]):
        by_n = {o["n"]: o for o in holder["options"]}
        assert by_n["1"].get("notes") is True
        assert "notes" not in by_n["2"]                       # no preview: the CLI offers no notes field there


def test_a_multi_question_menu_never_offers_notes():
    menu = _screen_menu()
    menu["parts"] = [{"index": 0, "question": menu["question"], "options": [dict(o) for o in menu["options"]]},
                     {"index": 1, "question": "Second?", "options": [dict(o) for o in menu["options"]]}]
    S.overlay(menu, [_q({"label": "Red", "preview": "R"}, {"label": "Blue", "preview": "B"}),
                     _q({"label": "Red", "preview": "R"}, {"label": "Blue", "preview": "B"})])
    for holder in [menu] + menu["parts"]:
        assert all("notes" not in o for o in holder["options"])


# ---------------- the answer: accepted only on a notes option, one line ----------------
MENU = {"question": QUESTION, "structured": True, "options": [
    {"n": "1", "label": "Red", "input_kind": "direct", "preview": "RED", "notes": True},
    {"n": "2", "label": "Blue", "input_kind": "direct"}]}
REFUSED = "pick an option or type your own answer, not both"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("ANSWER_TELEMETRY_PATH", str(tmp_path / "telemetry.jsonl"))
    s = ApprovalStore(db_path=str(tmp_path / "t.db"))
    s.migrate()
    return s


def _row(store, menu=MENU, op_key="menu:dev-demo:0123456789abcdef"):
    return store.create(from_agent="dev-demo", question=menu["question"], worker_kind="pane", kind="menu",
                        menu=menu, options=[o["label"] for o in menu["options"]], op_key=op_key,
                        origin="menu_bridge")


def _answer(store, rid, **kw):
    return G.apply_answer(store, rid, "option", fire=False, surface="web", **kw)


def test_a_pick_with_a_note_is_taken_on_an_option_that_offers_notes(store):
    rid = _row(store)
    r = _answer(store, rid, option_n="1", answer_text=NOTE)
    assert r["ok"] is True and r["applied"] is True
    row = store.get(rid)
    assert row["option_n"] == "1" and row["answer_text"] == NOTE


def test_words_with_a_pick_on_an_option_without_notes_are_still_refused(store):
    rid = _row(store)
    r = _answer(store, rid, option_n="2", answer_text=NOTE)
    assert r["ok"] is False and r["status"] == 400 and r["error"] == REFUSED
    assert store.get(rid)["status"] == "pending"


@pytest.mark.parametrize("bad", ["line one\nline two", "tab\there", "cr\rhere", "esc\x1b[1m", "nel\x85here",
                                 "ls\u2028here", "ps\u2029here"])
def test_a_note_is_one_line(store, bad):
    rid = _row(store)
    r = _answer(store, rid, option_n="1", answer_text=bad)
    assert r["ok"] is False and r["status"] == 400 and "one line" in r["error"]
    assert store.get(rid)["status"] == "pending"


# ---------------- the resume: arrows, n, the note, Enter; verified at every step ----------------
class _Pane:
    """A fake Claude preview menu, drawn from the real lab screen and driven by the keys the gateway sends."""

    def __init__(self, cursor=1, opens=True, echoes=True, gone=False):
        self.cursor, self.opens, self.echoes, self.gone = cursor, opens, echoes, gone
        self.open, self.typed, self.keys = False, "", []
        self.no_field = False      # a menu that offers no notes field (no Notes line at all)
        self.prose = False         # an agent's "Notes:" text above the menu
        self.sticky = False        # Enter leaves the menu on screen
        self.narrow = False        # an 80-column pane: a long note is drawn "Notes <head>…" over a bare ":"
        self.squeeze = False       # ...and the long note squeezes option 1 to " 1.Red" (no "1. " row left)
        self.vanish_on_type = False  # the menu leaves the screen while the note is typed
        self.question_off = False  # once a note is typed, it scrolls the question off: the menu reads as not there
        self.sent_text = False

    def text(self):
        if self.gone:
            return ""
        out = []
        for line in _fixture("closed").splitlines():
            if line.lstrip("❯ ").startswith(("1. ", "2. ")):
                n = line.lstrip("❯ ")[0]
                line = ("❯ " if n == str(self.cursor) else "  ") + line.lstrip("❯ ")
                if self.squeeze and n == "1" and self.open and len(self.typed) > 40:
                    line = " 1." + line.split("1. ", 1)[1]
            if "Notes:" in line:
                if self.no_field:
                    continue
                body = "press n to add notes" if not self.open else (self.typed or "Add notes on this design…")
                col = line.split("Notes:")[0]
                if self.narrow and len(body) > 40:
                    out += [col + "Notes " + body[:44] + "…", col + ":"]
                    continue
                line = col + "Notes: " + body
            if self.open and "n to add notes · Esc" in line:
                line = line.replace("n to add notes · Esc", "n to add notes · ctrl+g to edit in Vim · Esc")
            out.append(line)
        return (PROSE if self.prose else "") + "\n".join(out)

    def tmux(self, *args):
        if args[0] == "capture-pane":
            return types.SimpleNamespace(returncode=0, stdout=self.text())
        if args[0] == "send-keys":
            rest = list(args[3:])
            if rest[0] == "-l":
                self.keys.append(("-l", rest[1]))
                if self.open and self.echoes:
                    self.typed += rest[1]
                self.sent_text = True
                if self.vanish_on_type:
                    self.gone = True
            else:
                for k in rest:
                    self.keys.append(k)
                    if k == "Down":
                        self.cursor = min(2, self.cursor + 1)
                    elif k == "Up":
                        self.cursor = max(1, self.cursor - 1)
                    elif k == "n" and self.opens:
                        self.open = True
                    elif k == "Enter" and not self.sticky:
                        self.gone = True
            return types.SimpleNamespace(returncode=0, stdout="")
        return types.SimpleNamespace(returncode=0, stdout="")


@pytest.fixture
def pane(monkeypatch):
    p = _Pane()

    @contextlib.contextmanager
    def _guard(session):
        yield True

    @contextlib.contextmanager
    def _lock(session):
        yield

    monkeypatch.setattr(G, "_tmux", p.tmux)
    monkeypatch.setattr(G, "_tmux_session_names", lambda: ["lab-seat"])
    monkeypatch.setattr(G, "_current_menu",
                        lambda s: None if p.gone else _AS.parse_pending_menu(p.text().splitlines()))
    monkeypatch.setattr(G, "_ledger_menu_matches", lambda s, q, menu=None: not p.gone and not (p.question_off and p.sent_text))
    monkeypatch.setattr(G, "_pane_guard", _guard)
    monkeypatch.setattr(G, "_session_send_lock", _lock)
    monkeypatch.setattr(G, "_is_gemini_session", lambda s: False)
    monkeypatch.setattr(G, "_is_codex_session", lambda s: False)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    return p


def test_a_note_on_the_option_the_cursor_starts_on_steps_off_and_back_first(pane):
    """2.1.284 answers a note on the start option as "(notes only)": an arrow landing on it selects it."""
    ok, info = G.menu_resume_note("lab-seat", "1", NOTE, expect_question=QUESTION)
    assert ok is True and pane.keys == ["Down", "Up", "n", ("-l", NOTE), "Enter"]


def test_the_last_option_steps_up_and_back(pane):
    pane.cursor = 2
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is True and pane.keys == ["Up", "Down", "n", ("-l", NOTE), "Enter"]


def test_a_round_trip_that_does_not_land_back_types_nothing(pane, monkeypatch):
    real = pane.tmux

    def stuck_up(*args):
        if args[0] == "send-keys" and "Up" in args[3:]:
            pane.keys.append("Up")                                     # pressed, but the cursor does not move
            return types.SimpleNamespace(returncode=0, stdout="")
        return real(*args)
    monkeypatch.setattr(G, "_tmux", stuck_up)
    ok, info = G.menu_resume_note("lab-seat", "1", NOTE, expect_question=QUESTION)
    assert ok is False and info["reason"] == "unverified_focus" and info["phase"] == 1
    assert pane.keys == ["Down", "Up"]


def test_the_note_is_delivered_by_arrows_n_text_enter_and_never_a_digit(pane):
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is True and info.get("note") is True and info.get("note_seen") is True
    assert pane.keys == ["Down", "n", ("-l", NOTE), "Enter"]
    assert not any(k in ("1", "2") for k in pane.keys)


def test_a_field_that_does_not_open_types_nothing_and_presses_no_enter(pane):
    pane.opens = False
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is False and info["reason"] == "notes_field_closed" and info["phase"] == 2
    assert pane.keys == ["Down", "n"]


def test_a_note_the_screen_does_not_show_is_still_submitted_and_left_to_the_transcript(pane):
    """gm msg_a3f944bd: the field was seen open and the same menu is up, so the note went into it; a drawing this
    reader does not know must not strand the agent on its menu. note_seen=False: only the agent's answer confirms."""
    pane.echoes = False
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is True and info["note_seen"] is False
    assert pane.keys == ["Down", "n", ("-l", NOTE), "Enter"]


def test_a_menu_that_left_while_the_note_was_typed_gets_no_enter(pane):
    pane.vanish_on_type = True
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is False and info["reason"] == "menu_gone" and info["phase"] == 3
    assert "Enter" not in pane.keys


def test_a_menu_already_gone_gets_no_key(pane):
    pane.gone = True
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is False and info["reason"] == "menu_gone"
    assert pane.keys == []


# ---------------- the resume routes a noted pick to the notes path ----------------
class _Transport(types.SimpleNamespace):
    _is_terminal_menu = staticmethod(G._is_terminal_menu)
    note_is_one_line = staticmethod(G.note_is_one_line)

    def __init__(self, note_result=(True, {})):
        super().__init__(key_calls=[], note_calls=[], text_calls=[], note_result=note_result)

    def menu_resume_keypress(self, session, key, expect_question=None):
        self.key_calls.append(key)
        return True, {}

    def menu_resume_note(self, session, key, note, expect_question=None):
        self.note_calls.append((key, note))
        return self.note_result

    def menu_resume_free_text(self, session, key, text, expect_question=None):
        self.text_calls.append((key, text))
        return True, {}


def _answered(store, option_n, answer_text=None):
    menu = dict(MENU, source_session="lab-seat")
    rid = _row(store, menu=menu)
    store.record_answer(rid, "option", answer_text, option_n=option_n)
    return rid


@pytest.fixture
def transport(monkeypatch):
    t = _Transport()
    monkeypatch.setattr(approval_resume, "_menu_transport", lambda: t)
    monkeypatch.setattr(approval_resume, "_session_is_live", lambda session, live_fn=None: True)
    monkeypatch.setattr(approval_resume, "_headless_session", lambda session: False)
    return t


def test_a_pick_with_a_note_resumes_through_the_notes_path(store, transport):
    rid = _answered(store, "1", NOTE)
    approval_resume.fire_resume(store.get(rid), store)
    assert transport.note_calls == [("1", NOTE)] and transport.key_calls == []
    assert store.get(rid)["status"] == "resumed"


def test_a_pick_without_a_note_keeps_the_digit_path(store, transport):
    rid = _answered(store, "1")
    approval_resume.fire_resume(store.get(rid), store)
    assert transport.key_calls == ["1"] and transport.note_calls == []


# ---------------- the evidence: the note is in the agent's answer (annotations[question].notes) ----------------
import json  # noqa: E402

import menu_answer_evidence as E  # noqa: E402

SID = "lab-session-notes-0001"
TOOL = "toolu_test_notes_0001"


def _log(tmp_path, notes, picked="Red"):
    """A Claude Code session log holding the ask and its answer, shaped as the lab session wrote it."""
    d = tmp_path / "projects" / "-home-lab"
    d.mkdir(parents=True)
    ask = {"message": {"content": [{"type": "tool_use", "id": TOOL, "name": "AskUserQuestion",
                                    "input": {"questions": [{"question": QUESTION}]}}]}}
    ann = {QUESTION: {"preview": "RED", **({"notes": notes} if notes is not None else {})}}
    res = {"message": {"content": [{"type": "tool_result", "tool_use_id": TOOL, "content": "The user answered"}]},
           "toolUseResult": {"answers": {QUESTION: picked}, "annotations": ann}}
    (d / f"{SID}.jsonl").write_text(json.dumps(ask) + "\n" + json.dumps(res) + "\n")
    return str(tmp_path / "projects")


def test_answered_notes_reads_the_note_from_the_answer(tmp_path):
    projects = _log(tmp_path, NOTE)
    assert E.answered_notes(SID, TOOL, projects=projects) == {QUESTION: NOTE}
    assert E.answered_notes(SID, "toolu_other", projects=projects) is None      # no answer to that ask


def test_answered_notes_is_empty_when_answered_without_a_note(tmp_path):
    assert E.answered_notes(SID, TOOL, projects=_log(tmp_path, None)) == {}


def _answered_with_session(store, answer_text):
    menu = dict(MENU, source_session="lab-seat", instance=TOOL)
    rid = store.create(from_agent="dev-demo", question=QUESTION, worker_kind="pane", kind="menu", menu=menu,
                       options=[o["label"] for o in MENU["options"]], op_key="menu:dev-demo:00000000000000bb",
                       origin="menu_bridge", provider="claude", provider_session_id=SID)
    store.record_answer(rid, "option", answer_text, option_n="1")
    return rid


def _telemetry(tmp_path):
    p = tmp_path / "telemetry.jsonl"
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


@pytest.mark.parametrize("logged, seen, event, reason, via, status", [
    (NOTE, True, "delivery_confirmed", None, None, "resumed"),
    ("a different note", True, "delivery_failed", "note_not_in_result", None, "resume_failed"),  # the lost note shows
    ("NO-LOG", True, "delivery_failed", "note_unverified", None, "resumed"),                     # no answer logged yet
    # the note arrived but not the pick: "(notes only)" (a note on the start option) or another label
    ((NOTE, "(notes only)"), True, "delivery_failed", "pick_not_in_result", None, "resume_failed"),
    ((NOTE, "Blue"), True, "delivery_failed", "pick_not_in_result", None, "resume_failed"),
    ((NOTE, "Red (Recommended)"), True, "delivery_confirmed", None, None, "resumed"),   # the tag is not the label
    # Enter went without the note on screen (gm msg_a3f944bd): the agent's answer alone decides.
    (NOTE, False, "delivery_confirmed", None, "transcript", "resumed"),
    ("a different note", False, "delivery_failed", "note_not_in_result", None, "resume_failed"),
    ("NO-LOG", False, "delivery_failed", "note_unverified_unseen", None, "resumed"),
])
def test_the_resume_checks_the_note_in_the_agents_answer(store, transport, tmp_path, monkeypatch,
                                                          logged, seen, event, reason, via, status):
    transport.note_result = (True, {"attempts": 1, "note": True, "note_seen": seen})
    if logged == "NO-LOG":
        (tmp_path / "projects").mkdir()
        monkeypatch.setattr(E, "CLAUDE_PROJECTS", str(tmp_path / "projects"))
    else:
        notes, picked = logged if isinstance(logged, tuple) else (logged, "Red")
        monkeypatch.setattr(E, "CLAUDE_PROJECTS", _log(tmp_path, notes, picked))
    monkeypatch.setattr(approval_resume, "NOTE_EVIDENCE_WAITS_S", (0,))
    rid = _answered_with_session(store, NOTE)
    approval_resume.fire_resume(store.get(rid), store)
    assert transport.note_calls == [("1", NOTE)]
    rows = [r for r in _telemetry(tmp_path) if r.get("id") == rid and r.get("lane") == "menu_note"]
    assert [r["event"] for r in rows] == [event] and rows[0].get("reason") == reason
    assert rows[0].get("delivered_via") == via
    assert store.get(rid)["status"] == status             # never "answered" again: the pick landed, no re-fire


# ---------------- review r1 (#943): the menu's own notes line, never text elsewhere on the pane ----------------
PROSE = "● Notes: release notes for v2 are below\n  Notes: press n to add notes\n"


def test_notes_text_above_the_menu_is_never_read_as_its_field():
    closed, typed = _fixture("closed"), _fixture("typed")
    assert G._notes_closed(PROSE + closed) is True
    assert G._notes_line(PROSE + typed) == NOTE
    # prose alone (no menu below it) is no notes field, open or closed
    assert G._notes_line(PROSE) is None and not G._notes_closed(PROSE) and not G._notes_field_open(PROSE)


def test_a_menu_without_a_notes_field_gets_no_n_and_no_note(pane):
    pane.no_field = True
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is False and info["reason"] == "no_notes_field"
    assert pane.keys == ["Down"]                           # never `n`, never the note, never Enter


def test_prose_above_a_menu_without_notes_does_not_open_the_way(pane):
    pane.no_field, pane.prose = True, True
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is False and info["reason"] == "no_notes_field" and "n" not in pane.keys


def test_a_menu_that_stays_after_enter_is_unverified_not_delivered(pane):
    pane.sticky = True
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is False and info["reason"] == "unverified_submit" and info["phase"] == 4
    assert pane.keys.count("Enter") == 2


def test_a_multi_select_question_never_offers_notes():
    menu = _screen_menu()
    q = _q({"label": "Red", "preview": "R"}, {"label": "Blue", "preview": "B"})
    q["multiSelect"] = True
    S.overlay(menu, [q])
    assert all("notes" not in o for o in menu["options"])


@pytest.mark.parametrize("reason", ["notes_field_closed", "unverified_note"])   # no_notes_field: waits again (below)
def test_a_failed_note_replay_is_a_failed_resume(store, tmp_path, monkeypatch, reason):
    t = _Transport(note_result=(False, {"reason": reason, "phase": 2}))
    monkeypatch.setattr(approval_resume, "_menu_transport", lambda: t)
    monkeypatch.setattr(approval_resume, "_session_is_live", lambda session, live_fn=None: True)
    monkeypatch.setattr(approval_resume, "_headless_session", lambda session: False)
    rid = _answered(store, "1", NOTE)
    approval_resume.fire_resume(store.get(rid), store)
    row = store.get(rid)
    assert row["status"] == "resume_failed" and reason in (row.get("resume_error") or "")
    assert t.key_calls == []                               # never retried as a plain digit


def test_a_card_an_agent_posted_is_not_typed_into_a_notes_field(store, transport):
    menu = dict(MENU, source_session="lab-seat")
    rid = store.create(from_agent="dev-demo", question=QUESTION, worker_kind="pane", kind="menu", menu=menu,
                       options=[o["label"] for o in MENU["options"]])        # no menu: key, no bridge origin
    store.record_answer(rid, "option", NOTE, option_n="1")
    approval_resume.fire_resume(store.get(rid), store)
    assert transport.note_calls == [] and transport.key_calls == ["1"]


def test_the_field_is_the_last_notes_line_of_the_menu():
    """An option's own text that starts with "Notes:" sits above the field: the field is the menu's last such line."""
    typed = _fixture("typed").splitlines()
    i = next(k for k, line in enumerate(typed) if line.lstrip("❯ ").startswith("2. "))
    typed.insert(i + 1, "     Notes: an option description that starts like the field")
    assert G._notes_line("\n".join(typed)) == NOTE


# ---------------- a long note in a narrow pane (web r120 e2e, card apr_fbc6f89d: unverified_note, no Enter) ----------------
LONG = NOTE + " and make the border a little thicker too"


def test_a_long_note_in_a_narrow_pane_is_read_as_the_field_on_the_real_screens():
    """At 80 columns a note that no longer fits is drawn "Notes <head>…" with the colon alone below it."""
    short, cut = _fixture("typed_narrow_short"), _fixture("typed_narrow")
    longest = _fixture("typed_narrow_long")
    assert G._notes_line(short) == NOTE
    assert G._notes_line(cut) == "LAB note: darker, please and make the border…"
    for screen in (cut, longest):
        assert G._notes_field_open(screen) is True and G._notes_closed(screen) is False
        assert G._note_on_screen(screen, LONG) is True
    assert G._note_on_screen(cut, "something else entirely") is False


def test_a_notes_word_without_the_colon_below_it_is_not_the_field():
    """Only the drawn pair counts: a line starting "Notes " needs the bare colon right under it, in its column."""
    typed = _fixture("typed_narrow").splitlines()
    i = next(n for n, line in enumerate(typed) if line.lstrip().startswith("Notes "))
    assert G._notes_line("\n".join(typed[:i + 1] + typed[i + 2:])) is None              # colon line gone
    moved = typed[:i + 1] + [" " + typed[i + 1]] + typed[i + 2:]                         # colon in another column
    assert G._notes_line("\n".join(moved)) is None
    closed = _fixture("closed").splitlines()
    j = next(n for n, line in enumerate(closed) if "Notes:" in line)
    closed.insert(j + 1, "  Notes about the blue one")                                 # words below the field
    assert G._notes_line("\n".join(closed)) == "press n to add notes"


def test_a_long_note_in_a_narrow_pane_is_delivered(pane):
    pane.narrow = True
    ok, info = G.menu_resume_note("lab-seat", "2", LONG, expect_question=QUESTION)
    assert ok is True and info.get("note") is True
    assert pane.keys == ["Down", "n", ("-l", LONG), "Enter"]


# ---------------- a long note that squeezes option 1 (web r120 re-run, card apr_d69b7aab: no "1. " row left) ----------------
SQUEEZED_HEAD = "TEST note from avatar-dev r120 re-run: I'd li…"
SQUEEZED_NOTE = ("TEST note from avatar-dev r120 re-run: I'd like \"two tabs\" 👍 ❤️ 👍🏽 — status on the first tab with the "
                 "health line saying when it was last checked")


def test_a_squeezed_option_column_still_finds_the_field_on_the_real_screen():
    """The live screen: option 1 drawn as "    One page, two" / " 1.sections"; the field is read below the last option."""
    screen = _fixture("typed_squeezed")
    assert not any(line.lstrip("❯ ").startswith("1. ") for line in screen.splitlines())
    assert G._notes_line(screen) == SQUEEZED_HEAD
    assert G._notes_field_open(screen) is True and G._notes_closed(screen) is False
    assert G._note_on_screen(screen, SQUEEZED_NOTE) is True


def test_numbered_prose_above_the_menu_is_still_never_read():
    """The anchor is the menu's LAST numbered row: a numbered list with a "Notes:" line above the menu stays out."""
    above = "● Steps:\n  1. build\n  Notes: release notes for v2\n  2. ship\n"
    assert G._notes_line(above) is None                                       # above its own last row: not a field
    assert G._notes_line(above + _fixture("typed_squeezed")) == SQUEEZED_HEAD
    assert G._notes_line(above + _fixture("closed")) == "press n to add notes"
    no_field = "\n".join(line for line in _fixture("closed").splitlines() if "Notes:" not in line)
    assert G._notes_line(above + no_field) is None                            # the list's "Notes:" never opens the way


def test_a_long_note_that_squeezes_option_one_is_delivered(pane):
    pane.narrow = pane.squeeze = True
    ok, info = G.menu_resume_note("lab-seat", "2", LONG, expect_question=QUESTION)
    assert ok is True and info.get("note") is True
    assert pane.keys == ["Down", "n", ("-l", LONG), "Enter"]


# ---------------- the field is read in the preview box's column (gm msg_a3f944bd matrix, lab 80 columns) ----------------
BESIDE_NOTE = ("It's \"fine\" 👍 ❤️ 👍🏽 — keep the status on top, logs below, collapsed; no raw traces for anyone. ")


def test_option_text_beside_the_field_does_not_hide_it_on_the_real_screen():
    """Option 3's wrapped second line sits left of the field on the same row; tmux pads the VS16 heart."""
    screen = _fixture("typed_beside")
    row = next(line for line in screen.splitlines() if "Notes " in line)
    assert not row.lstrip().startswith("Notes")                                # the row starts with option text
    assert G._notes_line(screen).startswith('It\'s "fine" 👍 ❤️ 👍🏽 — keep the status on top')
    assert G._notes_field_open(screen) is True and G._note_on_screen(screen, BESIDE_NOTE) is True


def test_a_notes_word_off_the_box_column_or_inside_the_box_is_not_the_field():
    typed = _fixture("typed").splitlines()
    k = next(i for i, line in enumerate(typed) if "Notes:" in line)
    moved = list(typed)
    moved[k] = " " + typed[k]                                                    # one column right of the box edge
    assert G._notes_line("\n".join(moved)) is None
    boxed = list(typed)
    b = next(i for i, line in enumerate(typed) if "\u2514\u2500" in line)
    edge = typed[b].index("\u2514")
    boxed.insert(b, " " * edge + "\u2502 Notes: a preview line inside the box \u2502")   # inside the box, above its bottom
    del boxed[k + 1]                                                             # and no field below the box
    assert G._notes_line("\n".join(boxed)) is None
    assert G._notes_line("\n".join(typed[:b])) is None                          # no box bottom: no field


@pytest.mark.parametrize("note", ["❤️ first, then words", "👍🏽 skin tone first", "a family 👨‍👩‍👧 here"])
def test_emoji_the_terminal_draws_differently_still_match(note):
    """A terminal may drop or pad a variation selector, a skin-tone modifier or a ZWJ: the head is compared without."""
    typed = _fixture("typed")
    drawn = note.replace("\ufe0f", "").replace("\U0001f3fd", " ").replace("\u200d", "")
    assert G._note_on_screen(typed.replace(NOTE, drawn), note) is True
    assert G._note_on_screen(typed.replace(NOTE, "something else"), note) is False


# ---------------- a wide pane: a long note wraps under the field until the question scrolls off (matrix, 100/160) ----------------
WIDE_BASE = ("It's \"fine\" 👍 ❤️ 👍🏽 — keep the status on top, logs below, collapsed; no raw traces for anyone. "
             "Shaw's note: make the health line say when it was last checked, and keep it readable on a phone. ")
WIDE_NOTE = (WIDE_BASE * 12)[:1990].rstrip()


def test_the_fields_own_footer_says_it_holds_the_typing_on_the_real_screens():
    assert G._notes_field_focused(_fixture("closed")) is False
    assert G._notes_field_focused(_fixture("open")) is True and G._notes_field_focused(_fixture("typed")) is True
    assert G._notes_field_focused(_fixture("typed_wide_scrolled")) is True


def test_a_note_scrolled_past_its_head_is_seen_by_its_tail_while_the_field_has_the_keys():
    screen = _fixture("typed_wide_scrolled")                     # the bottom of a 100-column lab screen
    assert G._notes_line(screen) is None                         # no box, no "Notes" line: the head is off the top
    assert G._note_on_screen(screen, WIDE_NOTE) is True
    assert G._note_on_screen(screen, WIDE_NOTE + " and one more line") is False
    closed = screen.replace("ctrl+g to edit in Vim · ", "")     # the field no longer holds the typing
    assert G._note_on_screen(closed, WIDE_NOTE) is False


def test_a_menu_whose_question_scrolled_off_is_still_answered_while_its_field_is_up(pane):
    pane.question_off = True
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is True and info["note_seen"] is True
    assert pane.keys == ["Down", "n", ("-l", NOTE), "Enter"]


def test_enter_counts_only_once_the_field_is_gone_too(pane):
    """With the question off the top, the menu check alone would pass the first Enter; the field still holds the keys."""
    pane.question_off = pane.sticky = True
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is False and info["reason"] == "unverified_submit"
    assert pane.keys == ["Down", "n", ("-l", NOTE), "Enter", "Enter"]


def test_a_field_up_without_the_note_on_screen_still_submits_for_the_transcript(pane):
    pane.question_off, pane.echoes = True, False
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is True and info["note_seen"] is False


def test_old_menu_rows_left_under_the_new_composer_are_not_a_field():
    """After a submit tmux kept the old menu's last rows (field + footer) under the new composer (lab, 80 columns)."""
    screen = _fixture("submitted_stale")
    assert "ctrl+g to edit in Vim" in screen and "Notes It's" in screen
    assert G._notes_field_focused(screen) is False


# ---------------- a refusal before anything was typed: the card waits again and says so (gm msg_63344d82) ----------------
@pytest.mark.parametrize("info", [{"reason": "unverified_focus", "detail": "cursor/target off-part", "phase": 1},
                                  {"reason": "no_notes_field", "phase": 2},
                                  {"reason": "send_failed", "phase": 1}])
def test_a_note_refused_before_typing_waits_again_in_plain_words_and_a_second_tap_answers(store, transport, info):
    rid = _answered(store, "1", NOTE)
    transport.note_result = (False, info)
    approval_resume.fire_resume(store.get(rid), store)
    row = store.get(rid)
    assert row["status"] == "pending" and row["answer_text"] is None and row["option_n"] is None
    assert row["resume_error"] == approval_resume.NOTE_NOT_SENT
    assert row["resume_error"].startswith("Not sent:") and "Tap your answer again" in row["resume_error"]
    assert store.record_answer(rid, "option", NOTE, option_n="1")              # the second tap
    assert store.get(rid)["resume_error"] is None                              # the notice ends with it
    transport.note_result = (True, {"attempts": 1, "note": True, "note_seen": True})
    approval_resume.fire_resume(store.get(rid), store)
    assert store.get(rid)["status"] == "resumed" and len(transport.note_calls) == 2
    assert transport.key_calls == []                                           # never retried as a plain digit


@pytest.mark.parametrize("info", [{"reason": "notes_field_closed", "phase": 2},     # `n` went to the screen
                                  {"reason": "unverified_submit", "phase": 4},      # the note was typed
                                  {"reason": "send_failed", "phase": 3}])
def test_a_note_refused_after_keys_reached_the_field_is_not_offered_again(store, transport, info):
    rid = _answered(store, "1", NOTE)
    transport.note_result = (False, info)
    approval_resume.fire_resume(store.get(rid), store)
    assert store.get(rid)["status"] == "resume_failed"


def test_the_feeds_carry_the_not_sent_words_on_a_waiting_card_only(store, transport, monkeypatch):
    rid = _answered(store, "1", NOTE)
    transport.note_result = (False, {"reason": "unverified_focus", "phase": 1})
    approval_resume.fire_resume(store.get(rid), store)
    monkeypatch.setattr(G, "ApprovalStore", lambda: store)                     # never the live store
    monkeypatch.setattr(G, "QuestionnaireStore", None)                         # the merge fails open: no live read
    monkeypatch.setattr(G, "_perm_pseudo_rows", lambda: [])
    rows = {r["id"]: r for r in G._pending_rows(None)}
    assert rows[rid]["not_sent"] == approval_resume.NOTE_NOT_SENT
    spec = importlib.util.spec_from_file_location("approval_cli_notes", os.path.join(_HERE, "approval.py"))
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    assert cli._feed_row(store.get(rid))["not_sent"] == approval_resume.NOTE_NOT_SENT
    assert cli._feed_row({**store.get(rid), "status": "resume_failed"})["not_sent"] is None


# ---------------- review of #947: never Enter once the footer says the field let go of the typing ----------------
def test_a_field_that_closed_while_the_note_was_typed_gets_no_enter(pane):
    """The menu is up, the note is not on screen and the footer has no "ctrl+g to edit": Enter would send the pick alone."""
    pane.echoes = False
    real = pane.tmux

    def closes_on_type(*args):
        out = real(*args)
        if args[0] == "send-keys" and args[3:4] == ("-l",):
            pane.open = False                                          # the field let go of the typing
        return out
    pane.tmux = closes_on_type
    G._tmux = closes_on_type
    ok, info = G.menu_resume_note("lab-seat", "2", NOTE, expect_question=QUESTION)
    assert ok is False and info["reason"] == "notes_field_closed" and info["phase"] == 3
    assert "Enter" not in pane.keys


def test_a_step_off_that_does_not_move_types_nothing(pane, monkeypatch):
    real = pane.tmux

    def stuck_down(*args):
        if args[0] == "send-keys" and "Down" in args[3:]:
            pane.keys.append("Down")                                   # pressed, but the cursor stays on 1
            return types.SimpleNamespace(returncode=0, stdout="")
        return real(*args)
    monkeypatch.setattr(G, "_tmux", stuck_down)
    ok, info = G.menu_resume_note("lab-seat", "1", NOTE, expect_question=QUESTION)
    assert ok is False and info["reason"] == "unverified_focus" and info["detail"] == "round trip did not move"
    assert pane.keys == ["Down"]
