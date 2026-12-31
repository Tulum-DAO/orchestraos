"""A seat switched headless is never armed for blue-green rotation (it cannot swap yet: its green would be a TUI and
its mail would follow the retired supervisor). Switching on moves state/wal/<seat>.bg_enabled aside and switching off
puts it back; bg_beat.armed_roots skips a headless seat even when a flag was armed again or a beat is forced.
Temp data dirs only."""
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (str(ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)
import headless_switch as HS  # noqa: E402
from lineage_daemon.wal import bg_beat  # noqa: E402


@pytest.fixture
def orch(tmp_path):
    (tmp_path / "state" / "wal").mkdir(parents=True)
    return tmp_path


def _wal(orch):
    return orch / "state" / "wal"


def _flags(orch, seat):
    w = _wal(orch)
    return ((w / f"{seat}.bg_enabled").exists(), (w / f"{seat}.bg_enabled.held-headless").exists())


# --- the switch holds the flag ---------------------------------------------------------------------------

def test_switching_on_moves_the_flag_aside_and_off_puts_it_back(orch):
    (_wal(orch) / "dev-demo.bg_enabled").write_text("armed by ops\n")
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    assert _flags(orch, "dev-demo") == (False, True)
    assert (_wal(orch) / "dev-demo.bg_enabled.held-headless").read_text() == "armed by ops\n"
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)        # again: still held, nothing lost
    assert _flags(orch, "dev-demo") == (False, True)
    HS.set_switch("dev-demo", False, runtime="claude", orch_dir=orch)
    assert _flags(orch, "dev-demo") == (True, False)
    assert (_wal(orch) / "dev-demo.bg_enabled").read_text() == "armed by ops\n"


def test_a_seat_that_was_never_armed_stays_unarmed(orch):
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    HS.set_switch("dev-demo", False, runtime="claude", orch_dir=orch)
    assert _flags(orch, "dev-demo") == (False, False)


def test_switching_off_never_overwrites_a_flag_armed_since(orch):
    (_wal(orch) / "dev-demo.bg_enabled").write_text("old\n")
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    (_wal(orch) / "dev-demo.bg_enabled").write_text("new\n")              # someone armed it again
    HS.set_switch("dev-demo", False, runtime="claude", orch_dir=orch)
    assert (_wal(orch) / "dev-demo.bg_enabled").read_text() == "new\n"
    assert _flags(orch, "dev-demo") == (True, False)                      # the superseded held flag is dropped


def test_a_flag_removed_on_purpose_is_never_brought_back(orch):
    # re-armed while headless, then switched off; later disarmed on purpose (the anti-orphan disarm), then
    # another on/off cycle: the old held flag must not resurrect it.
    (_wal(orch) / "dev-demo.bg_enabled").write_text("old\n")
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    (_wal(orch) / "dev-demo.bg_enabled").write_text("new\n")
    HS.set_switch("dev-demo", False, runtime="claude", orch_dir=orch)
    (_wal(orch) / "dev-demo.bg_enabled").unlink()                         # disarmed on purpose
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    HS.set_switch("dev-demo", False, runtime="claude", orch_dir=orch)
    assert _flags(orch, "dev-demo") == (False, False)


@pytest.mark.parametrize("state", ["PREWARMING", "READY", "SWAPPING", "DEGRADED"])
def test_switching_on_mid_rotation_is_refused_and_changes_nothing(orch, state):
    (_wal(orch) / "dev-demo.bg_enabled").write_text("")
    (_wal(orch) / "dev-demo.bg.json").write_text(json.dumps({"state": state, "root": "dev-demo"}))
    with pytest.raises(ValueError, match=f"in flight \\({state}\\)"):
        HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    assert HS.is_headless("dev-demo", orch_dir=orch) is False and not HS.switch_path(orch).exists()
    assert _flags(orch, "dev-demo") == (True, False)


@pytest.mark.parametrize("doc", [json.dumps({"state": "SOLO"}), json.dumps({"state": "DRAINED"}),
                                 json.dumps({"state": "RETIRE_PENDING"}), "{garbled", json.dumps(["READY"])])
def test_switching_on_at_rest_is_allowed(orch, doc):
    (_wal(orch) / "dev-demo.bg.json").write_text(doc)
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    assert HS.is_headless("dev-demo", orch_dir=orch)


def test_switching_off_mid_rotation_is_allowed(orch):
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    (_wal(orch) / "dev-demo.bg.json").write_text(json.dumps({"state": "READY"}))
    HS.set_switch("dev-demo", False, runtime="claude", orch_dir=orch)
    assert HS.is_headless("dev-demo", orch_dir=orch) is False


def test_a_flag_that_cannot_move_is_reported_not_raised(orch, capsys):
    (_wal(orch) / "dev-demo.bg_enabled").write_text("")
    blocker = _wal(orch) / "dev-demo.bg_enabled.held-headless"
    blocker.mkdir()
    (blocker / "x").write_text("")                                        # a non-empty dir: os.replace fails
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    assert HS.is_headless("dev-demo", orch_dir=orch)
    assert "could not move the blue-green flag" in capsys.readouterr().err


def test_a_refused_switch_touches_no_flag(orch):
    (_wal(orch) / "qa-demo.bg_enabled").write_text("")
    with pytest.raises(ValueError):
        HS.set_switch("qa-demo", True, runtime="codex", orch_dir=orch)
    assert _flags(orch, "qa-demo") == (True, False)


def test_other_seats_flags_are_untouched(orch):
    (_wal(orch) / "gm.bg_enabled").write_text("")
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    assert _flags(orch, "gm") == (True, False)


def test_no_wal_dir_is_fine(tmp_path):
    (tmp_path / "state").mkdir()
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=tmp_path)
    assert HS.is_headless("dev-demo", orch_dir=tmp_path)


# --- the beat skips a headless seat ------------------------------------------------------------------------

AGENTS = [{"agent_id": "dev-demo", "runtime": "claude"}, {"agent_id": "gm", "runtime": "claude"}]


def _arm(orch, *seats):
    for s in seats:
        (_wal(orch) / f"{s}.bg_enabled").write_text("")


def test_armed_roots_skips_a_headless_seat_armed_again(orch, capsys):
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    _arm(orch, "dev-demo", "gm")                                          # re-armed after the switch
    assert bg_beat.armed_roots(AGENTS, str(_wal(orch))) == ["gm"]
    assert "headless: dev-demo NOT armed" in capsys.readouterr().out


def test_not_even_a_forced_beat_arms_a_headless_seat(orch):
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    assert bg_beat.armed_roots(AGENTS, str(_wal(orch)), force_roots={"dev-demo", "gm"}) == ["gm"]


def test_switched_off_seat_is_armed_as_before(orch, capsys):
    _arm(orch, "dev-demo")
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    HS.set_switch("dev-demo", False, runtime="claude", orch_dir=orch)
    assert bg_beat.armed_roots(AGENTS, str(_wal(orch))) == ["dev-demo"]
    assert "headless" not in capsys.readouterr().out


def test_an_unarmed_headless_seat_is_skipped_quietly(orch, capsys):
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    assert bg_beat.armed_roots(AGENTS, str(_wal(orch))) == []
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("doc", [None, "{not json", json.dumps([1]), json.dumps({"seats": [1]}),
                                 json.dumps({"seats": {"dev-demo": {"headless": "yes", "runtime": "claude"}}}),
                                 json.dumps({"seats": {"dev-demo": {"headless": False, "runtime": "claude"}}})])
def test_no_or_unreadable_or_off_switch_reads_as_not_headless(orch, doc):
    if doc is not None:
        (orch / "state" / "headless-seats.json").write_text(doc)
    _arm(orch, "dev-demo")
    assert bg_beat.armed_roots(AGENTS, str(_wal(orch))) == ["dev-demo"]


def test_the_beat_agrees_with_is_headless(orch):
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    HS.set_switch("gm", False, runtime="claude", orch_dir=orch)
    got = bg_beat._headless_roots(str(_wal(orch)))
    assert got == {s for s in ("dev-demo", "gm") if HS.is_headless(s, orch_dir=orch)} == {"dev-demo"}


def test_an_unarmed_seat_stuck_in_degraded_may_switch_on(orch):
    (_wal(orch) / "dev-demo.bg.json").write_text(json.dumps({"state": "DEGRADED"}))
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    assert HS.is_headless("dev-demo", orch_dir=orch)


@pytest.mark.parametrize("state", ["PREWARMING", "READY", "SWAPPING", "DEGRADED"])
def test_a_headless_seat_with_a_rotation_in_flight_is_said_every_beat(orch, capsys, state):
    # switched on while a green was spawning (the check saw SOLO): the beat must not go quiet about it
    HS.set_switch("dev-demo", True, runtime="claude", orch_dir=orch)
    (_wal(orch) / "dev-demo.bg.json").write_text(json.dumps({"state": state}))
    assert bg_beat.armed_roots(AGENTS, str(_wal(orch))) == []
    assert f"dev-demo has a rotation in flight ({state})" in capsys.readouterr().out


def test_the_core_names_no_runtime():
    src = (HERE / "lineage_daemon" / "wal" / "bg_beat.py").read_text()
    body = src[src.index("def _headless_roots"):src.index("def _runtime_gated")]
    assert "claude" not in body.lower()
