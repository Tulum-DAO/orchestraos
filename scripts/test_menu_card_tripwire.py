"""A prompt on a seat's screen with no card for it pages gm once (Shaw ruling 2026-12-01). Scratch store and state
file; the mail and the pane capture are stubs, so nothing reaches gm, tmux or the live ledger."""
import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

import scripts.menu_card_tripwire as T

_HERE = Path(__file__).resolve().parent

# A built-in guard prompt as the detector reports it (no command parsed, so not a gateway perm: card).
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

# pm-intentmagic 2026-12-01 23:16-23:45Z, as on Shaw's screenshot: a subagent's Bash raised Claude Code's rm guard.
PM_INTENTMAGIC_SCREEN = """────────────────────────────────────────────────────────────────────────────────
 Bash command · from the general-purpose agent

   │ RB=~/intentmagic-deploy/functions/build/rollback-r2-20261201; mkdir -p $RB; chmod 700 $RB;
   │ D=/tmp/claude-1001/-home-shaw-repos-intentmagic-site/dab9f23a/scratchpad/r2a; comm -12 $D/deploy-names.txt $D/live-names.txt | xargs -P 8 -I{} sh -c
   │ 'gcloud functions describe {} --region us-east1 --format=yaml > '$RB'/{}.yaml
   │ 2>'$RB'/{}.err || echo FAIL {}'; ls $RB/*.yaml | wc -l; find $RB -name '*.err' -size +0 | head; rm -f $RB/*.err; cp $D/fn-list-before.csv $RB/
   Save rollback describes for live functions

 │ Dangerous rm operation on possibly-empty variable path: $RB/*.err in `rm -f $RB/*.err` (rewrite it as "${RB:?}"/*.err or use a literal path)

 Do you want to proceed?
 ❯ 1. Yes
   2. No

 Esc to cancel · Tab to amend"""


@pytest.fixture
def box(tmp_path):
    db = tmp_path / "tasks.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE approval_requests (id TEXT, from_agent TEXT, op_key TEXT, status TEXT, kind TEXT)")
    # an OLD, already-answered card of the seat's: never the card for a prompt showing now
    c.execute("INSERT INTO approval_requests VALUES ('apr_old', 'pm-intentmagic', "
              "'menu:pm-intentmagic:48aa5e9c40d9dee1', 'resumed', 'menu')")
    c.commit(); c.close()
    sent = []

    def tick(fleet, now, screen="", **kw):
        kw.setdefault("send_fn", lambda s, text, age: sent.append((s, text)) or True)
        return T.check(fleet, now=now, db_path=db, state_path=tmp_path / "state.json",
                       capture_fn=lambda s: screen() if callable(screen) else screen, **kw)
    return db, sent, tick


def _card(db, op_key, status="pending", from_agent="pm-intentmagic"):
    c = sqlite3.connect(db)
    c.execute("INSERT INTO approval_requests VALUES ('apr_new', ?, ?, ?, 'menu')", [from_agent, op_key, status])
    c.commit(); c.close()


def _detector():
    spec = importlib.util.spec_from_file_location("agent_status_tw", _HERE / "agent-status.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_the_detector_reads_last_nights_subagent_prompt_as_a_permission_menu_with_its_command():
    """Pin: the 12-01 screen IS reported (kind=permission, the command + the guard reason as context), so the gateway
    serves it as a perm: card. The bridge deliberately never ledgers a permission prompt."""
    A = _detector()
    lines = PM_INTENTMAGIC_SCREEN.split("\n")
    menu = A.parse_pending_menu(lines, now=0, has_composer_box=bool(A._find_chrome(lines, lines)))
    assert menu["kind"] == "permission"
    assert menu["question"].startswith("Do you want to proceed?")
    assert [o["label"] for o in menu["options"]] == ["Yes", "No"]
    assert "rm -f $RB/*.err" in menu["context"] and "Dangerous rm operation" in menu["context"]


def test_a_permission_prompt_with_its_command_is_the_gateways_card_and_stays_silent(box):
    db, sent, tick = box
    menu = {**RM_GUARD, "kind": "permission", "context": "rm -f $RB/*.err\nDangerous rm operation"}
    fleet = {"pm-intentmagic": {"state": "working", "pending_menu": menu}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0) == [] and sent == []


def test_a_permission_prompt_with_no_command_is_terminal_only_and_pages(box):
    db, sent, tick = box
    fleet = {"pm-intentmagic": {"state": "working", "pending_menu": {**RM_GUARD, "kind": "permission"}}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0) == ["pm-intentmagic"]


def test_a_guard_menu_with_only_an_old_resumed_row_pages_gm_once_after_60_s(box):
    db, sent, tick = box
    fleet = {"pm-intentmagic": {"state": "waiting_permission", "pending_menu": RM_GUARD}}
    assert tick(fleet, 1000.0) == []                       # first sight starts the clock
    assert tick(fleet, 1059.0) == []                       # inside the grace
    assert tick(fleet, 1061.0) == ["pm-intentmagic"]
    assert "Dangerous rm operation" in sent[0][1] and "1. Yes" in sent[0][1]
    assert tick(fleet, 1200.0) == []                       # one mail per prompt
    assert len(sent) == 1


def test_the_menus_own_pending_card_keeps_it_silent(box):
    db, sent, tick = box
    _card(db, T._menu_op_key("pm-intentmagic", RM_GUARD))
    fleet = {"pm-intentmagic": {"state": "waiting_permission", "pending_menu": RM_GUARD}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0) == [] and sent == []


def test_a_pending_card_for_an_earlier_menu_does_not_answer_a_new_one(box):
    db, sent, tick = box
    _card(db, "menu:pm-intentmagic:0123456789abcdef")      # a stale card of the seat's, another menu
    fleet = {"pm-intentmagic": {"state": "waiting_permission", "pending_menu": RM_GUARD}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0) == ["pm-intentmagic"]


def test_another_card_of_the_seats_does_not_answer_its_menu(box):
    db, sent, tick = box
    _card(db, "some-other-op")                             # an approval the seat filed, not this menu
    fleet = {"pm-intentmagic": {"state": "waiting_permission", "pending_menu": RM_GUARD}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0) == ["pm-intentmagic"]


def test_an_underscore_in_another_seats_name_is_not_a_wildcard(box):
    db, sent, tick = box
    _card(db, "menu:pmXintentmagic:0123456789abcdef", from_agent="pmXintentmagic")
    fleet = {"pm_intentmagic": {"state": "waiting", "pending_menu": None}}
    tick(fleet, 1000.0, screen=RM_SCREEN)
    assert tick(fleet, 1100.0, screen=RM_SCREEN) == ["pm_intentmagic"]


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
    assert tick(fleet, 1100.0, screen="❯ \n") == [] and sent == []
    tick(fleet, 1200.0, screen=RM_SCREEN)
    assert tick(fleet, 1300.0, screen=RM_SCREEN) == ["a", "b"]  # the same check does fire on a real prompt
    T.check({"c": {"state": "idle", "pending_menu": None}}, now=1000.0, db_path=db, state_path=db.parent / "s2.json",
            capture_fn=lambda s: reads.append(s) or RM_SCREEN, send_fn=lambda *a: True)
    assert reads == ["c"]                       # an "idle" seat is read too: the detector is what is being policed


def test_a_prompt_under_a_busy_parent_is_read_from_the_screen(box):
    db, sent, tick = box
    fleet = {"pm-intentmagic": {"state": "thinking", "pending_menu": None}}
    tick(fleet, 1000.0, screen=PM_INTENTMAGIC_SCREEN)
    assert tick(fleet, 1100.0, screen=PM_INTENTMAGIC_SCREEN) == ["pm-intentmagic"]


def test_a_ticking_line_above_the_prompt_does_not_restart_its_clock(box):
    """r1 S2: a timer or counter near a live prompt must not make it a new prompt every tick."""
    db, sent, tick = box
    fleet = {"s": {"state": "working", "pending_menu": None}}
    n = iter(range(1000))
    screen = lambda: f"✻ Running subagent… ({next(n)}s · {next(n)} tokens)\n" + RM_SCREEN  # noqa: E731
    tick(fleet, 1000.0, screen=screen)
    tick(fleet, 1030.0, screen=screen)
    assert tick(fleet, 1061.0, screen=screen) == ["s"]
    assert tick(fleet, 1200.0, screen=screen) == [] and len(sent) == 1


def test_two_different_guard_prompts_in_a_row_are_two_prompts(box):
    db, sent, tick = box
    fleet = {"s": {"state": "working", "pending_menu": None}}
    tick(fleet, 1000.0, screen=RM_SCREEN)
    assert tick(fleet, 1100.0, screen=RM_SCREEN) == ["s"]
    tick(fleet, 1160.0, screen=PM_INTENTMAGIC_SCREEN)
    assert tick(fleet, 1260.0, screen=PM_INTENTMAGIC_SCREEN) == ["s"]


def test_one_missed_tick_or_a_scan_error_does_not_page_the_same_prompt_again(box):
    """r1 S3: the same prompt never mails twice because one scan missed it."""
    db, sent, tick = box
    seen = {"s": {"state": "waiting", "pending_menu": RM_GUARD}}
    tick(seen, 1000.0)
    assert tick(seen, 1100.0) == ["s"]
    tick({"s": {"state": "working", "pending_menu": None}}, 1160.0, screen="❯ \n")  # one flicker
    tick({"s": {"state": None, "pending_menu": None, "scan_error": True}}, 1220.0)  # not looked at
    tick(seen, 1280.0)
    assert tick(seen, 1400.0) == [] and len(sent) == 1
    for t in (1500.0, 1560.0, 1620.0):                     # really gone: ABSENT_TICKS clean ticks
        tick({"s": {"state": "working", "pending_menu": None}}, t, screen="❯ \n")
    tick(seen, 1700.0)
    assert tick(seen, 1800.0) == ["s"]                     # back again = a new prompt


def test_a_failed_send_waits_before_the_seat_is_tried_again(box):
    db, sent, tick = box
    tries = []
    fleet = {"s": {"state": "waiting", "pending_menu": RM_GUARD}}
    fail = lambda s, text, age: tries.append(s) and False  # noqa: E731
    tick(fleet, 1000.0, send_fn=fail)
    tick(fleet, 1100.0, send_fn=fail)
    tick(fleet, 1160.0, send_fn=fail)
    assert tries == ["s"]
    assert tick(fleet, 1100.0 + T.RETRY_AFTER_S) == ["s"]


def test_skip_listed_seats_never_page(box):
    db, sent, tick = box
    fleet = {"lab-1": {"state": "waiting", "pending_menu": RM_GUARD}}
    for t in (1000.0, 1100.0, 1200.0):
        assert tick(fleet, t, skip=lambda s: s.startswith("lab-")) == []
    assert sent == []


def test_with_the_kill_switch_on_gm_gets_one_summary_not_a_page_per_seat(box):
    db, sent, tick = box
    fleet = {"a": {"state": "waiting", "pending_menu": RM_GUARD}, "b": {"state": "waiting", "pending_menu": RM_GUARD}}
    for t in (1000.0, 1100.0, 1200.0):
        tick(fleet, t, killswitch=True)
    assert [s for s, _ in sent] == [T.KILLSWITCH_SEAT]
    assert "a:" in sent[0][1] and "b:" in sent[0][1]
    assert tick(fleet, 1300.0) == ["a", "b"]               # switch off: the seats page as usual


def test_sending_stops_for_the_tick_once_the_budget_is_spent(box):
    db, sent, tick = box
    fleet = {f"s{i}": {"state": "waiting", "pending_menu": RM_GUARD} for i in range(4)}
    tick(fleet, 1000.0)
    t = iter([0.0, 0.0, 0.0, 99.0, 99.0, 99.0, 99.0])
    assert tick(fleet, 1100.0, clock=lambda: next(t)) == ["s0", "s1"]
    assert tick(fleet, 1160.0) == ["s2", "s3"]             # the rest go next tick


def test_the_send_uses_this_installs_own_msg_store():
    """r1 B1: never a path from one box; the interpreter that runs the bridge."""
    argv = T.send_argv("pm-intentmagic", 75, "/tmp/body.txt")
    assert argv[0] == sys.executable
    assert Path(argv[1]) == _HERE.parent / "msg_store.py" and Path(argv[1]).exists()
    assert argv[2:7] == ["send", "--from", "menu-card-tripwire", "--to", "gm"]
    assert argv[-2:] == ["--body-file", "/tmp/body.txt"]


def test_the_tripwire_runs_even_when_the_bridge_raises(monkeypatch):
    """r1 S5: a bridge that raises is exactly when menus go without cards."""
    sys.path.insert(0, str(_HERE))
    import approval_schema
    import menu_bridge as mb
    ran = []

    class _Store:
        def migrate(self):
            pass

    def boom(*a, **k):
        raise RuntimeError("reconciler fell over")

    monkeypatch.setattr(approval_schema, "ApprovalStore", _Store)
    monkeypatch.setattr(mb, "collect_live", lambda: {"s": {"state": "waiting", "pending_menu": RM_GUARD}})
    monkeypatch.setattr(mb, "make_instance_fn", lambda: None)
    monkeypatch.setattr(mb, "run_pickup_cron", boom)
    monkeypatch.setattr(mb, "_run_tripwire", lambda fleet, now: ran.append(sorted(fleet)))
    with pytest.raises(RuntimeError):
        mb.main(["--cron"], now=1000.0)
    assert ran == [["s"]]


def test_the_bridge_hands_the_tripwire_its_skip_list_and_kill_switch(monkeypatch, tmp_path):
    sys.path.insert(0, str(_HERE))
    import menu_bridge as mb
    got = {}
    monkeypatch.setattr(mb, "_load_pickup_cfg", lambda: {"skip_prefixes": ["lab-"]})
    monkeypatch.setattr(mb, "SURFACE_PICKUP_KILLSWITCH", str(tmp_path / "OFF"))
    (tmp_path / "OFF").write_text("")
    mb._run_tripwire({}, 1.0, check=lambda fleet, now, skip, killswitch: got.update(skip=skip, ks=killswitch) or [])
    assert got["ks"] is True and got["skip"]("lab-7") and not got["skip"]("gm")
