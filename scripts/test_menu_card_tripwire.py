"""A prompt on a seat's screen with no card for it pages gm once (Shaw ruling 2026-12-01). Scratch store and state
file; the mail and the pane capture are stubs, so nothing reaches gm, tmux or the live ledger."""
import sqlite3

import pytest

import scripts.menu_card_tripwire as T

# pm-intentmagic, 2026-12-01 ~23:4xZ: a subagent's Bash raised Claude Code's built-in guard and no card appeared.
RM_GUARD = {"question": "Dangerous rm operation on possibly-empty variable path. Do you want to proceed?",
            "options": [{"n": "1", "label": "Yes"}, {"n": "2", "label": "No"}]}
RM_SCREEN = """● Bash(rm -rf "$OUT_DIR"/*)
  ⎿  Running…

 Bash command

   rm -rf "$OUT_DIR"/*
   Remove the previous build output

 Dangerous rm operation on possibly-empty variable path

 Do you want to proceed?
 ❯ 1. Yes
   2. No

 Esc to cancel"""


@pytest.fixture
def box(tmp_path):
    db = tmp_path / "tasks.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE approval_requests (id TEXT, from_agent TEXT, op_key TEXT, status TEXT, kind TEXT)")
    # tonight's collision: the bridged key belonged to an OLD, resumed row
    c.execute("INSERT INTO approval_requests VALUES ('apr_old', 'pm-intentmagic', "
              "'menu:pm-intentmagic:48aa5e9c40d9dee1', 'resumed', 'menu')")
    c.commit(); c.close()
    sent = []

    def tick(fleet, now, screen=""):
        return T.check(fleet, now=now, db_path=db, state_path=tmp_path / "state.json",
                       capture_fn=lambda s: screen, send_fn=lambda s, text, age: sent.append((s, text)) or True)
    return db, sent, tick


def _card(db, op_key, status="pending", from_agent="pm-intentmagic"):
    c = sqlite3.connect(db)
    c.execute("INSERT INTO approval_requests VALUES ('apr_new', ?, ?, ?, 'menu')", [from_agent, op_key, status])
    c.commit(); c.close()


def test_tonights_rm_guard_menu_with_only_a_resumed_row_pages_gm_once_after_60_s(box):
    db, sent, tick = box
    fleet = {"pm-intentmagic": {"state": "waiting_permission", "pending_menu": RM_GUARD}}
    assert tick(fleet, 1000.0) == []                       # first sight starts the clock
    assert tick(fleet, 1059.0) == []                       # inside the grace
    assert tick(fleet, 1061.0) == ["pm-intentmagic"]
    assert "Dangerous rm operation" in sent[0][1] and "1. Yes" in sent[0][1]
    assert tick(fleet, 1200.0) == []                       # one mail per prompt
    assert len(sent) == 1


def test_a_pending_menu_card_for_the_seat_keeps_it_silent(box):
    db, sent, tick = box
    _card(db, "menu:pm-intentmagic:0123456789abcdef")
    fleet = {"pm-intentmagic": {"state": "waiting_permission", "pending_menu": RM_GUARD}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0) == [] and sent == []


def test_another_card_of_the_seats_does_not_answer_its_menu(box):
    db, sent, tick = box
    _card(db, "some-other-op")                             # an approval the seat filed, not this menu
    fleet = {"pm-intentmagic": {"state": "waiting_permission", "pending_menu": RM_GUARD}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0) == ["pm-intentmagic"]


def test_a_prompt_the_detector_missed_is_read_from_a_waiting_seats_screen(box):
    db, sent, tick = box
    fleet = {"pm-intentmagic": {"state": "waiting_permission", "pending_menu": None}}
    tick(fleet, 1000.0, screen=RM_SCREEN)
    assert tick(fleet, 1100.0, screen=RM_SCREEN) == ["pm-intentmagic"]
    assert "Do you want to proceed?" in sent[0][1]


def test_a_plain_screen_is_never_a_prompt_and_every_seat_is_read(box):
    db, sent, tick = box
    reads = []
    fleet = {"a": {"state": "working", "pending_menu": None}, "b": {"state": "waiting", "pending_menu": None}}
    tick(fleet, 1000.0, screen="❯ \n")
    assert tick(fleet, 1100.0, screen="❯ \n") == []
    T.check({"c": {"state": "idle", "pending_menu": None}}, now=1000.0, db_path=db, state_path=db.parent / "s2.json",
            capture_fn=lambda s: reads.append(s) or RM_SCREEN, send_fn=lambda *a: True)
    assert reads == ["c"]                       # an "idle" seat is read too: the detector is what is being policed


def test_a_subagents_prompt_under_a_thinking_parent_is_read_from_the_screen(box):
    """pm-intentmagic 2026-12-01: the subagent's rm-guard left its parent busy with no pending menu."""
    db, sent, tick = box
    fleet = {"pm-intentmagic": {"state": "thinking", "pending_menu": None}}
    tick(fleet, 1000.0, screen=RM_SCREEN)
    assert tick(fleet, 1100.0, screen=RM_SCREEN) == ["pm-intentmagic"]


def test_a_new_prompt_on_the_same_seat_mails_again_and_a_cleared_one_resets(box):
    db, sent, tick = box
    fleet = {"pm-intentmagic": {"state": "waiting_permission", "pending_menu": RM_GUARD}}
    tick(fleet, 1000.0); tick(fleet, 1100.0)
    other = {"pm-intentmagic": {"state": "waiting", "pending_menu": {"question": "Which plan?",
                                                                     "options": [{"n": "1", "label": "Pro"}]}}}
    tick(other, 1200.0)
    assert tick(other, 1300.0) == ["pm-intentmagic"]
    assert len(sent) == 2
