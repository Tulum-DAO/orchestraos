"""A prompt on a seat's screen with no card for it pages gm once (Shaw ruling 2026-12-01). Scratch store and state
file; the mail and the pane capture are stubs, so nothing reaches gm, tmux or the live ledger."""
import importlib.util
import json
import re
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

# A seat's screen on 2026-12-01 (23:16-23:45Z): a subagent's Bash raised Claude Code's rm guard (paths shortened).
PM_INTENTMAGIC_SCREEN = """────────────────────────────────────────────────────────────────────────────────
 Bash command · from the general-purpose agent

   │ RB=~/deploy/functions/build/rollback-r2-20261201; mkdir -p $RB; chmod 700 $RB;
   │ D=/tmp/scratch/r2a; comm -12 $D/deploy-names.txt $D/live-names.txt | xargs -P 8 -I{} sh -c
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


PERM = {**RM_GUARD, "kind": "permission", "context": "rm -f $RB/*.err\nDangerous rm operation"}


def test_a_permission_prompt_the_gateway_served_recently_is_its_card_and_stays_silent(box):
    db, sent, tick = box
    logged = []
    fleet = {"pm-intentmagic": {"state": "working", "pending_menu": PERM}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0, served_fn=lambda s, m, now: 12.0, log=logged.append) == [] and sent == []
    assert tick(fleet, 1160.0, served_fn=lambda s, m, now: 3.0, log=logged.append) == []
    assert logged == ["pm-intentmagic: prompt is carded (perm: row on the gateway feed 12 s ago)"]   # where it went, logged once


def test_a_permission_prompt_the_gateway_never_served_pages(box):
    """gm (b): a perm: row counts only with positive evidence that the gateway had it on the feed."""
    db, sent, tick = box
    fleet = {"pm-intentmagic": {"state": "working", "pending_menu": PERM}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0, served_fn=lambda s, m, now: None) == ["pm-intentmagic"]


def test_a_permission_prompt_last_served_long_ago_pages(box):
    db, sent, tick = box
    fleet = {"pm-intentmagic": {"state": "working", "pending_menu": PERM}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0, served_fn=lambda s, m, now: T.SERVED_WINDOW_S + 1.0) == ["pm-intentmagic"]


def test_a_permission_prompt_with_no_command_is_terminal_only_and_pages(box):
    db, sent, tick = box
    fleet = {"pm-intentmagic": {"state": "working", "pending_menu": {**RM_GUARD, "kind": "permission"}}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0, served_fn=lambda s, m, now: 1.0) == ["pm-intentmagic"]


def test_a_codex_permission_prompt_no_device_may_answer_pages_even_when_served(box):
    """r2 SF1: the gateway serves a codex menu as terminal-only."""
    db, sent, tick = box
    codex = {**PERM, "menu_family": "codex", "answer_in_terminal": True}
    fleet = {"codex-seat": {"state": "working", "pending_menu": codex}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0, served_fn=lambda s, m, now: 1.0) == ["codex-seat"]


def test_the_tripwires_copies_of_the_gateways_rules_match_the_gateway():
    """The tripwire restates three gateway rules to keep its cron light; any drift is a red here."""
    import scripts.watch_gateway as G
    assert T.PERM_INSTANCE_LEDGER.resolve() == Path(G._PERM_INSTANCE_LEDGER).resolve()
    for menu in (PERM, {**PERM, "context": ""}, {**PERM, "menu_family": "codex"}, {**PERM, "answer_in_terminal": True},
                 {**RM_GUARD, "kind": "options"}, {**RM_GUARD, "kind": "options", "answer_in_terminal": True}, None):
        assert T.terminal_only(menu) == G._terminal_only(menu), menu
    for q, ctx in (("Do you want to proceed?", ""), ("Do you want to proceed? [Bash]", PERM["context"]),
                   ("  Do you   want to proceed? ", "rm -rf x")):
        assert T.perm_digest("seat-1", q, ctx) == G._perm_digest("seat-1", q, ctx)


def test_the_served_evidence_is_the_gateways_own_ledger_entry_for_this_prompt(monkeypatch, tmp_path):
    led = tmp_path / "ledger.json"
    monkeypatch.setattr(T, "PERM_INSTANCE_LEDGER", led)
    key = f"s|{T.perm_digest('s', PERM['question'], PERM['context'])}"
    led.write_text('{"%s": {"phase": "present", "last_present_ts": 950.0}}' % key)
    assert T.perm_served_age("s", PERM, 1000.0) == 50.0
    assert T.perm_served_age("s", {**PERM, "context": "rm -rf /other"}, 1000.0) is None   # another prompt
    led.write_text('{"%s": {"phase": "gone", "last_present_ts": 950.0}}' % key)
    assert T.perm_served_age("s", PERM, 1000.0) is None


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


def test_a_detector_that_misses_one_tick_while_the_screen_shows_the_prompt_does_not_mail_twice(box):
    """r2 SF3: the same prompt keeps one identity whichever reader saw it."""
    db, sent, tick = box
    seen = {"s": {"state": "waiting", "pending_menu": RM_GUARD}}
    missed = {"s": {"state": "working", "pending_menu": None}}
    tick(seen, 1000.0, screen=RM_SCREEN)
    assert tick(seen, 1061.0, screen=RM_SCREEN) == ["s"]
    for t, f in ((1120.0, missed), (1180.0, seen), (1240.0, seen), (1300.0, seen)):
        assert tick(f, t, screen=RM_SCREEN) == []
    assert len(sent) == 1


def test_a_detector_alternating_every_tick_still_pages(box):
    db, sent, tick = box
    seen = {"s": {"state": "waiting", "pending_menu": RM_GUARD}}
    missed = {"s": {"state": "working", "pending_menu": None}}
    tick(seen, 1000.0, screen=RM_SCREEN)
    tick(missed, 1030.0, screen=RM_SCREEN)
    assert tick(seen, 1061.0, screen=RM_SCREEN) == ["s"]


def test_a_rotating_spinner_above_the_prompt_does_not_restart_its_clock(box):
    db, sent, tick = box
    fleet = {"s": {"state": "working", "pending_menu": None}}
    spin = iter(["✻ Pondering… (3s)", "✶ Thinking… (9s)", "✳ Brewing… (15s)", "✢ Musing… (21s)"])
    screen = lambda: "\n".join(RM_SCREEN.splitlines()[:3] + [next(spin)] + RM_SCREEN.splitlines()[3:])  # noqa: E731
    tick(fleet, 1000.0, screen=screen)
    tick(fleet, 1030.0, screen=screen)
    assert tick(fleet, 1061.0, screen=screen) == ["s"]


def test_two_commands_with_the_same_guard_reason_are_two_prompts(box):
    """r2 L1: the identity holds the command, not only the reason above the question."""
    db, sent, tick = box
    other = RM_SCREEN.replace('rm -rf "$OUT_DIR"/*', 'rm -rf "$TMP_DIR"/*')
    fleet = {"s": {"state": "working", "pending_menu": None}}
    tick(fleet, 1000.0, screen=RM_SCREEN)
    assert tick(fleet, 1100.0, screen=RM_SCREEN) == ["s"]
    tick(fleet, 1160.0, screen=other)
    assert tick(fleet, 1260.0, screen=other) == ["s"]


def test_a_seat_the_detector_could_not_scan_is_still_read_from_its_screen(box):
    """r2 SF4: a detector that crashes on a prompt screen must not hide the prompt."""
    db, sent, tick = box
    fleet = {"s": {"state": None, "pending_menu": None, "scan_error": True}}
    tick(fleet, 1000.0, screen=PM_INTENTMAGIC_SCREEN)
    assert tick(fleet, 1100.0, screen=PM_INTENTMAGIC_SCREEN) == ["s"]


def test_an_unrelated_pending_card_of_the_seat_does_not_answer_a_screen_prompt(box):
    """r2 SF6: a merge card waiting on Shaw is not the card for a stuck guard prompt."""
    db, sent, tick = box
    c = sqlite3.connect(db)
    c.execute("INSERT INTO approval_requests VALUES ('apr_merge', 's', 'merge-pr-1', 'pending', 'decision')")
    c.commit(); c.close()
    fleet = {"s": {"state": "working", "pending_menu": None}}
    tick(fleet, 1000.0, screen=RM_SCREEN)
    assert tick(fleet, 1100.0, screen=RM_SCREEN) == ["s"]


def test_an_agents_reply_that_asks_in_prose_is_not_a_prompt(box):
    """r2 SF7: the phrase plus a numbered list in a reply, with the composer below it, is not a menu."""
    db, sent, tick = box
    prose = ("● Two ways to go:\n  1. Rebuild the index\n  2. Keep the old one\n  Do you want to proceed with 1?\n\n"
             "────────────────────────────\n❯ \n────────────────────────────\n  ⏵⏵ bypass permissions on · 41% context\n")
    fleet = {"s": {"state": "idle", "pending_menu": None}}
    tick(fleet, 1000.0, screen=prose)
    assert tick(fleet, 1100.0, screen=prose) == [] and sent == []


def test_a_state_file_that_is_not_a_dict_does_not_stop_every_later_tick(box, tmp_path):
    db, sent, tick = box
    (tmp_path / "state.json").write_text("[1, 2]")
    fleet = {"s": {"state": "waiting", "pending_menu": RM_GUARD}}
    tick(fleet, 1000.0)
    assert tick(fleet, 1100.0) == ["s"]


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
    t = iter([0.0, 6.0, 6.0, 12.0])                       # each send takes 6 s: two fit the 10 s budget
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
    probe = lambda fleet, now, skip, killswitch: got.update(skip=skip, ks=killswitch) or []  # noqa: E731
    mb._run_tripwire({}, 1.0, check=probe)
    assert got["ks"] is True and got["skip"]("lab-7") and not got["skip"]("gm")
    (tmp_path / "OFF").unlink()
    monkeypatch.setattr(mb, "_load_pickup_cfg", lambda: {"enabled": True})
    mb._run_tripwire({}, 1.0, check=probe)
    assert got["ks"] is False
    monkeypatch.setattr(mb, "_load_pickup_cfg", lambda: {"enabled": False})   # r2 SF5: disabled = no cards either
    mb._run_tripwire({}, 1.0, check=probe)
    assert got["ks"] is True


def test_slow_screen_reads_do_not_spend_the_send_budget(box):
    """r3 SF5: under load the captures are slow; only mailing time counts."""
    db, sent, tick = box
    fleet = {f"s{i}": {"state": "waiting", "pending_menu": RM_GUARD} for i in range(4)}
    tick(fleet, 1000.0)
    t = iter(range(0, 10_000, 50))                          # the clock jumps 50 s between ANY two reads
    assert tick(fleet, 1100.0, clock=lambda: float(next(t)), send_fn=lambda *a: True) == ["s0"]   # 50 s for one send
    tick(fleet, 1160.0, clock=lambda: 0.0)
    assert len(sent) == 3


def test_a_detector_miss_does_not_page_a_permission_prompt_the_gateway_has_up(box):
    """r3 SF1: the tick the detector misses still checks the card for the menu it saw last."""
    db, sent, tick = box
    seen = {"s": {"state": "working", "pending_menu": PERM}}
    missed = {"s": {"state": "working", "pending_menu": None}}
    on_feed = lambda s, m, now: 5.0  # noqa: E731
    tick(seen, 1000.0, screen=RM_SCREEN, served_fn=on_feed)
    for t, f in ((1061.0, seen), (1120.0, missed), (1180.0, seen), (1240.0, missed)):
        assert tick(f, t, screen=RM_SCREEN, served_fn=on_feed) == []
    assert sent == []


def test_moving_the_highlight_or_a_resize_is_the_same_prompt(box):
    """r3 SF2: Shaw attaching from his phone and pressing down once must not page gm again."""
    db, sent, tick = box
    fleet = {"s": {"state": "working", "pending_menu": None}}
    moved = RM_SCREEN.replace(" ❯ 1. Yes\n   2. No", "   1. Yes\n ❯ 2. No")
    rewrapped = RM_SCREEN.replace('   rm -rf "$OUT_DIR"/*', '   rm -rf\n   "$OUT_DIR"/*')
    tick(fleet, 1000.0, screen=RM_SCREEN)
    assert tick(fleet, 1061.0, screen=RM_SCREEN) == ["s"]
    for t, scr in ((1120.0, moved), (1180.0, rewrapped), (1240.0, moved), (1300.0, RM_SCREEN)):
        assert tick(fleet, t, screen=scr) == []
    assert len(sent) == 1


def test_on_the_dashed_frame_two_commands_are_two_prompts(box):
    """r3 SF3: Claude Code 2.1.286+ draws a dashed rule between the command and the question."""
    db, sent, tick = box
    dashed = (_HERE / "fixtures" / "claude-2.1.295" / "perm_bash_dashed.pane.txt").read_text()
    other = dashed.replace("touch /tmp/probe-2-1-295.txt", "rm -rf /tmp/build-out")
    assert T.prompt_block(dashed) != T.prompt_block(other)
    fleet = {"s": {"state": "working", "pending_menu": None}}
    tick(fleet, 1000.0, screen=dashed)
    assert tick(fleet, 1100.0, screen=dashed) == ["s"]
    tick(fleet, 1160.0, screen=other)
    assert tick(fleet, 1260.0, screen=other) == ["s"]


def test_a_menu_card_the_agent_filed_itself_does_not_answer_a_screen_prompt(box):
    """r3 SF4: the 12-01 shape: the parent has its own card out, a subagent hits a guard the detector misses."""
    db, sent, tick = box
    c = sqlite3.connect(db)
    c.execute("INSERT INTO approval_requests VALUES ('apr_own', 's', 'authored-menu-7', 'pending', 'menu')")
    c.commit(); c.close()
    fleet = {"s": {"state": "working", "pending_menu": None}}
    tick(fleet, 1000.0, screen=RM_SCREEN)
    assert tick(fleet, 1100.0, screen=RM_SCREEN) == ["s"]


def _wrap(screen: str, cols: int) -> str:
    """The screen as tmux redraws it in a narrower window: every line hard-wrapped at cols."""
    return "\n".join(ln[i:i + cols] for ln in screen.splitlines() for i in range(0, max(len(ln), 1), cols))


def test_two_commands_that_differ_only_in_a_number_are_two_prompts(box):
    """r4 SF1: `gh pr merge 791` and `gh pr merge 792` are different prompts; the second one pages too."""
    db, sent, tick = box
    one = RM_SCREEN.replace('rm -rf "$OUT_DIR"/*', 'rm -rf "$OUT_DIR/run-1"/*')
    two = RM_SCREEN.replace('rm -rf "$OUT_DIR"/*', 'rm -rf "$OUT_DIR/run-2"/*')
    assert T.prompt_block(one) != T.prompt_block(two)
    fleet = {"s": {"state": "working", "pending_menu": None}}
    tick(fleet, 1000.0, screen=one)
    assert tick(fleet, 1061.0, screen=one) == ["s"]
    tick(fleet, 1100.0, screen=two)
    assert tick(fleet, 1161.0, screen=two) == ["s"]


def test_two_detector_menus_that_differ_only_in_a_number_are_two_prompts(box):
    """r4 SF1, the detector path: the identity keeps the digits of the command."""
    db, sent, tick = box
    a = {**RM_GUARD, "context": "gh pr merge 791"}
    b = {**RM_GUARD, "context": "gh pr merge 792"}
    tick({"s": {"state": "waiting", "pending_menu": a}}, 1000.0)
    assert tick({"s": {"state": "waiting", "pending_menu": a}}, 1061.0) == ["s"]
    tick({"s": {"state": "waiting", "pending_menu": b}}, 1100.0)
    assert tick({"s": {"state": "waiting", "pending_menu": b}}, 1161.0) == ["s"]


def test_a_narrow_window_is_the_same_prompt(box):
    """r4 SF2: Shaw attaching from his phone shrinks the window to ~60 columns; the subagent prompt keeps its key."""
    db, sent, tick = box
    narrow = _wrap(PM_INTENTMAGIC_SCREEN, 60)
    assert len(narrow.splitlines()) > len(PM_INTENTMAGIC_SCREEN.splitlines()) + 3
    assert T.prompt_block(narrow) == T.prompt_block(PM_INTENTMAGIC_SCREEN)
    fleet = {"s": {"state": "working", "pending_menu": None}}
    tick(fleet, 1000.0, screen=PM_INTENTMAGIC_SCREEN)
    assert tick(fleet, 1061.0, screen=PM_INTENTMAGIC_SCREEN) == ["s"]
    for t, scr in ((1120.0, narrow), (1180.0, _wrap(PM_INTENTMAGIC_SCREEN, 45)), (1240.0, PM_INTENTMAGIC_SCREEN)):
        assert tick(fleet, t, screen=scr) == []
    assert len(sent) == 1


def test_long_options_that_wrap_apart_are_still_one_option_block(box):
    """r4 SF2: options more than 3 lines apart (a long label wrapped) still belong to the one prompt."""
    screen = RM_SCREEN.replace(" ❯ 1. Yes\n", " ❯ 1. Yes\n      first line of a long label\n      second line\n"
                                             "      third line\n      fourth line\n")
    block = T.prompt_block(screen)
    assert block.startswith("Bashcommand") and 'rm-rf"$OUT_DIR"/*' in block and block.endswith("2.No")


def test_with_the_pickup_off_a_permission_prompt_with_no_card_still_pages(box):
    """r4 SF3: perm: cards come from the gateway, not the pickup; a disabled pickup must not hide them."""
    db, sent, tick = box
    fleet = {"x": {"state": "working", "pending_menu": PERM}}
    tick(fleet, 1000.0, killswitch=True, served_fn=lambda s, m, now: None)
    assert "x" in tick(fleet, 1061.0, killswitch=True, served_fn=lambda s, m, now: None)
    assert tick(fleet, 1120.0, killswitch=True, served_fn=lambda s, m, now: 5.0) == []


def test_with_the_pickup_off_a_new_seat_showing_a_menu_sends_a_new_summary(box):
    """r4 SF3: one summary per spell hid every later menu; a new seat in the set is news."""
    db, sent, tick = box
    one = {"a": {"state": "waiting", "pending_menu": RM_GUARD}}
    two = {**one, "b": {"state": "waiting", "pending_menu": RM_GUARD}}
    tick(one, 1000.0, killswitch=True)
    tick(one, 1100.0, killswitch=True)
    tick(two, 1200.0, killswitch=True)
    tick(two, 1300.0, killswitch=True)
    assert [s for s, _ in sent] == [T.KILLSWITCH_SEAT, T.KILLSWITCH_SEAT]
    assert "b:" in sent[1][1]


def _rerender(screen: str, cols: int) -> str:
    """The screen as Claude Code redraws it at cols: a `│`-bordered line repeats its border on every row, a rule is
    redrawn at the new width, anything else is hard-wrapped (r5 SF-A: _wrap alone kept the border and rule counts)."""
    out = []
    for ln in screen.splitlines():
        if ln.strip() and set(ln.strip()) <= set("─"):
            out.append("─" * cols)
            continue
        m = re.match(r"^(\s*│\s)", ln)
        pre, body = (m.group(1), ln[m.end():]) if m else ("", ln)
        width = cols - len(pre)
        out += [pre + body[i:i + width] for i in range(0, max(len(body), 1), width)]
    return "\n".join(out)


def test_a_redraw_at_another_width_is_the_same_prompt(box):
    """r5 SF-A: the border and the rules are redrawn per row and per width; neither is identity."""
    for cols in (60, 45, 120):
        assert T.prompt_block(_rerender(PM_INTENTMAGIC_SCREEN, cols)) == T.prompt_block(PM_INTENTMAGIC_SCREEN), cols
    auq = (_HERE / "fixtures" / "claude-2.1.295" / "askuserquestion.pane.txt").read_text()
    assert T.prompt_block(_rerender(auq, 50)) == T.prompt_block(auq)


def test_a_ticking_counter_inside_the_prompt_does_not_restart_its_clock(box):
    """r5 LOW 5: a counter the walk does reach is blanked by _TICK_RE (the spinner test stops before it)."""
    db, sent, tick = box
    fleet = {"s": {"state": "working", "pending_menu": None}}
    n = iter(range(1000))
    screen = lambda: RM_SCREEN.replace("   Remove the previous build output",  # noqa: E731
                                       f"   Remove the previous build output (running {next(n)}s · {next(n)} tokens)")
    tick(fleet, 1000.0, screen=screen)
    tick(fleet, 1030.0, screen=screen)
    assert tick(fleet, 1061.0, screen=screen) == ["s"]


def test_with_the_pickup_off_the_summary_waits_its_grace_and_leaves_permission_prompts_out(box):
    """r5 SF-B: a permission prompt pages on its own (or is carded); the summary is for menus, after GRACE_S."""
    db, sent, tick = box
    fleet = {"p": {"state": "working", "pending_menu": PERM}}
    on_feed = lambda s, m, now: 5.0  # noqa: E731
    for t in (1000.0, 1030.0, 1100.0, 1200.0):
        tick(fleet, t, killswitch=True, served_fn=on_feed)
    assert sent == []
    menu = {"m": {"state": "waiting", "pending_menu": RM_GUARD}}
    tick(menu, 1300.0, killswitch=True)
    assert sent == []                                      # inside its grace: no summary yet
    tick(menu, 1361.0, killswitch=True)
    assert [s for s, _ in sent] == [T.KILLSWITCH_SEAT]


def test_a_corrupt_state_entry_does_not_stop_every_later_tick(box, tmp_path):
    """r5 LOW 6: the kill-switch block and the prune run guarded; the state is rewritten."""
    db, sent, tick = box
    (tmp_path / "state.json").write_text(json.dumps({T.KILLSWITCH_SEAT: {"retry_at": "soon", "last_seen": "x"}}))
    fleet = {"a": {"state": "waiting", "pending_menu": RM_GUARD}}
    tick(fleet, 1000.0, killswitch=True)
    tick(fleet, 1100.0, killswitch=True)                   # the bad retry_at raises here: reset, state still saved
    assert T.KILLSWITCH_SEAT not in json.loads((tmp_path / "state.json").read_text())
    tick(fleet, 1200.0, killswitch=True)
    assert json.loads((tmp_path / "state.json").read_text())[T.KILLSWITCH_SEAT]["last_seen"] == 1200.0
    assert [s for s, _ in sent] == [T.KILLSWITCH_SEAT]


def test_with_the_pickup_off_a_new_prompt_on_a_seat_already_summarised_is_news(box):
    """r6 SF-1: news is seat + prompt, not seat: a later stuck menu on the same seat sends a fresh summary."""
    db, sent, tick = box
    a = {"s": {"state": "waiting", "pending_menu": RM_GUARD}}
    b = {"s": {"state": "waiting", "pending_menu": {**RM_GUARD, "context": "gh pr merge 792"}}}
    tick(a, 1000.0, killswitch=True)
    tick(a, 1061.0, killswitch=True)
    tick(a, 1200.0, killswitch=True)
    tick(b, 1300.0, killswitch=True)
    tick(b, 1361.0, killswitch=True)
    tick(b, 1500.0, killswitch=True)
    assert [s for s, _ in sent] == [T.KILLSWITCH_SEAT, T.KILLSWITCH_SEAT]
    assert "gh pr merge 792" in sent[1][1]


def test_a_long_page_keeps_the_question_and_options():
    """r6 LOW 6: the tail runs top to bottom; a cut must drop the top, never the prompt itself."""
    text = "\n".join(["─" * 160] * 20) + "\n" + RM_SCREEN
    body = T.page_body("s", text, 90)
    assert "Do you want to proceed?" in body and "2. No" in body
    summary = T.page_body(T.KILLSWITCH_SEAT, "s:\n" + T.summary_tail(text), 0)
    assert "2. No" in summary


# --- Grok Build's directory-trust prompt (gm 2026-12-02: four grok workers sat on it unseen) ------------------------
# Real capture: grok 1.0.98 started in an untrusted directory on a lab tmux server, prompt not answered
# (fixtures/grok/trust_prompt_1.0.98.pane.txt, path scrubbed). Its choices are "Yes, proceed  y" / "No, quit  n":
# no numbered option, no footer, so the numbered-prompt test never saw it.
GROK_TRUST = (_HERE / "fixtures" / "grok" / "trust_prompt_1.0.98.pane.txt").read_text()


def test_a_grok_seat_stuck_on_its_trust_prompt_pages_gm_once(box):
    db, sent, tick = box
    fleet = {"grok-worker": {"state": "unknown", "runtime": "grok", "pending_menu": None}}
    assert tick(fleet, 1000.0, screen=GROK_TRUST) == []
    assert tick(fleet, 1061.0, screen=GROK_TRUST) == ["grok-worker"]
    assert tick(fleet, 1200.0, screen=GROK_TRUST) == []
    text = sent[0][1]
    assert "Do you trust the contents of this directory?" in text and "/home/orchestra/work/grok-seat" in text
    assert "Yes, proceed" in text and "No, quit" in text
    assert "Grok Build  1.0.98" not in text and "⣀" not in text     # the prompt, not the logo or the version line


def test_a_grok_trust_prompt_redrawn_at_another_width_is_the_same_prompt(box):
    db, sent, tick = box
    recentred = "\n".join(ln.strip() for ln in GROK_TRUST.splitlines())
    assert T.prompt_block(T.screen_prompt(recentred)) == T.prompt_block(T.screen_prompt(GROK_TRUST))
    fleet = {"g": {"state": "unknown", "pending_menu": None}}
    tick(fleet, 1000.0, screen=GROK_TRUST)
    assert tick(fleet, 1061.0, screen=recentred) == ["g"] and tick(fleet, 1200.0, screen=GROK_TRUST) == []


def test_grok_trust_prompts_for_two_directories_are_two_prompts():
    other = GROK_TRUST.replace("/home/orchestra/work/grok-seat", "/home/orchestra/work/other-seat")
    assert T.prompt_block(T.screen_prompt(other)) != T.prompt_block(T.screen_prompt(GROK_TRUST))


def test_the_grok_trust_question_in_prose_is_not_a_prompt():
    said = ("● Grok asks \"Do you trust the contents of this directory?\" on first start;\n"
            "  answer Yes, proceed  y   or   No, quit  n\n\n❯ \n")
    assert T.screen_prompt(said) is None
    scrolled = GROK_TRUST + "\n" + "\n".join(f"● line {i}" for i in range(12))  # answered, the seat moved on
    assert T.screen_prompt(scrolled) is None
    no_choices = "\n".join(ln for ln in GROK_TRUST.splitlines() if "Yes, proceed" not in ln)
    assert T.screen_prompt(no_choices) is None



def test_a_reply_quoting_the_trust_prompt_without_a_composer_is_not_a_prompt():
    """grok first pass on 2b20fd79: the question inside other text, then both choice lines, no composer below."""
    quoted = ("● Grok showed: Do you trust the contents of this directory?\n\n"
              "  Yes, proceed   y\n  No, quit   n\n")
    assert T.screen_prompt(quoted) is None
    apart = GROK_TRUST.replace("No, quit", "\nNo, quit")                 # the two choices not on adjacent lines
    assert T.screen_prompt(apart) is None


def test_another_grok_dialog_with_no_cancel_is_not_the_trust_prompt():
    other = GROK_TRUST.replace("No, quit                     n", "No, cancel                   n")
    assert T.screen_prompt(other) is None


def test_a_trust_question_wrapped_onto_two_lines_is_still_the_prompt():
    wrapped = GROK_TRUST.replace("Do you trust the contents of this directory?",
                                 "Do you trust the contents\n   of this directory?")
    found = T.screen_prompt(wrapped)
    assert found and found.startswith("Do you trust the contents") and found.endswith("No, quit                     n")


def test_blank_lines_between_the_question_and_the_choices_do_not_hide_it():
    """The lookback counts lines with text: blank rows a taller pane adds between them do not push the question out."""
    tall = GROK_TRUST.replace("posing security risks.", "posing security risks." + "\n" * 12)
    assert T.screen_prompt(tall) and "Do you trust" in T.screen_prompt(tall)
