"""profile_switcher's account pool: thresholds, the inert single-account switch, the terms gate, and
idle-only / handover-only rotation. Everything runs on a scratch orchestra dir; nothing touches a
live login, a live process, or ~/.claude."""
import itertools
import json
import os
from datetime import datetime

import pytest

import scripts.profile_switcher as PS

ACK = {"accounts": {"terms_ack": True}}
NO_ACK = {"accounts": {}}


def _rows(account, five, weekly, stale=False):
    return [{"provider": "claude", "account": account, "window": "5h", "used_pct": five, "stale": stale},
            {"provider": "claude", "account": account, "window": "weekly", "used_pct": weekly, "stale": stale}]


def _fleet(tmp_path):
    """A scratch fleet dir with every FLEET_REQUIRED entry."""
    f = tmp_path / "fleet"
    if not f.exists():
        for d in ("hooks", "skills", "agents", "commands"):
            (f / d).mkdir(parents=True)
        (f / "settings.json").write_text("{}")
        (f / "CLAUDE.md").write_text("# fleet")
    return f


def _provision(tmp_path, cfg_dir):
    f = _fleet(tmp_path)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    for name in PS.FLEET_REQUIRED:
        if not (cfg_dir / name).exists():
            (cfg_dir / name).symlink_to(f / name)


def _handover(tmp_path, *a, **k):
    return PS.handover_account(*a, fleet_dir=str(_fleet(tmp_path)), **k)


def _pool(tmp_path, *accounts, enabled=True, extra=(), provision=True):
    profiles = [{"id": a, "config_dir": str(tmp_path / f".claude-{a}"), "enrolled": True} for a in accounts]
    if provision:
        for a in accounts:
            _provision(tmp_path, tmp_path / f".claude-{a}")
    profiles += list(extra)
    PS.save_state(str(tmp_path), {"enabled": enabled, "active": accounts[0] if accounts else None,
                                  "profiles": profiles})
    return str(tmp_path)


HOT = _rows("default", 90, 50)                  # current account over the 5 h switch threshold
COOL = _rows("work", 10, 10)


# ---- thresholds --------------------------------------------------------------------------------

@pytest.mark.parametrize("five,weekly,level", [
    (79.9, 69.9, "ok"), (80, 10, "warn"), (10, 70, "warn"), (84.9, 79.9, "warn"),
    (85, 10, "switch"), (10, 80, "switch"), (100, 100, "switch"),
])
def test_default_thresholds(five, weekly, level):
    th = PS.pool_config(NO_ACK)["thresholds"]
    assert PS.account_level(_rows("a", five, weekly), "a", th)["level"] == level


def test_stale_missing_or_unknown_is_never_ok():
    th = PS.pool_config(NO_ACK)["thresholds"]
    assert PS.account_level(_rows("a", 10, 10, stale=True), "a", th)["level"] == "unknown"
    assert PS.account_level(_rows("a", 10, 10)[:1], "a", th)["level"] == "unknown"
    assert PS.account_level(_rows("a", None, None), "a", th)["level"] == "unknown"
    assert PS.account_level([], "a", th)["level"] == "unknown"
    # a known stale-free window over threshold still says switch even if the other is unknown
    assert PS.account_level(_rows("a", 90, 10)[:1], "a", th)["level"] == "switch"


def test_thresholds_are_configurable_and_garbage_falls_back():
    cfg = PS.pool_config({"accounts": {"warn_5h": 50, "switch_5h": 60, "warn_weekly": "x",
                                       "switch_weekly": 101, "terms_ack": "true"}})
    assert cfg["thresholds"] == {"warn": {"5h": 50.0, "weekly": 70.0}, "switch": {"5h": 60.0, "weekly": 80.0}}
    assert cfg["terms_ack"] is False                     # only a real boolean true acknowledges


# ---- the switch --------------------------------------------------------------------------------

def test_all_gates_open_switches_to_the_coolest_enrolled_account(tmp_path):
    d = _pool(tmp_path, "default", "work", "spare")
    rows = HOT + COOL + _rows("spare", 40, 40)
    dec = _handover(tmp_path, d, "default", rows, seat_idle=True, at_handover=True, config=ACK)
    assert dec["action"] == "switch" and dec["to"] == "work"
    assert dec["env"] == {"CLAUDE_CONFIG_DIR": str(tmp_path / ".claude-work")}


def test_one_enrolled_account_can_never_produce_a_switch(tmp_path):
    """INERT BY CONSTRUCTION: every combination of inputs, with exactly one enrolled account (and
    non-enrolled profiles beside it), yields no switch from any entry point."""
    others = [{"id": "work", "config_dir": str(tmp_path / ".claude-work"), "enrolled": False},
              {"id": "spare", "config_dir": str(tmp_path / ".claude-spare")}]
    d = _pool(tmp_path, "default", extra=others)
    for o in ("work", "spare"):                  # even fully provisioned, a non-enrolled dir is no target
        _provision(tmp_path, tmp_path / f".claude-{o}")
    row_sets = [HOT, HOT + COOL, HOT + _rows("spare", 1, 1), _rows("default", 100, 100) + COOL, []]
    seen = set()
    for rows, idle, handover, cfg, cur in itertools.product(
            row_sets, (True, False), (True, False), (ACK, NO_ACK), ("default", "work", "spare")):
        dec = _handover(tmp_path, d, cur, rows, seat_idle=idle, at_handover=handover, config=cfg)
        assert dec["action"] != "switch" and "env" not in dec
        seen.add(dec["reason"])
    assert seen == {"single-account"}
    now = datetime(2026, 11, 20, 12, 0)
    for exhausted in (True, False):
        assert PS.check_auto_switch(d, "default", exhausted, now, config=ACK)["action"] in ("noop",)
    assert PS.env_for_active(d, config=ACK) == {}
    with pytest.raises(RuntimeError):
        PS._switch_decision(PS.enrolled_accounts(PS.load_state(d)), PS.pool_config(ACK), "default",
                            others[0], seat_idle=True, at_handover=True)


def test_no_registry_at_all_is_inert(tmp_path):
    dec = _handover(tmp_path, str(tmp_path), "default", HOT + COOL, seat_idle=True, at_handover=True, config=ACK)
    assert dec == {"action": "noop", "reason": "single-account"}


def test_without_terms_ack_the_switch_refuses(tmp_path):
    d = _pool(tmp_path, "default", "work")
    for cfg in (NO_ACK, {}, {"accounts": {"terms_ack": False}}, {"accounts": {"terms_ack": 1}}):
        dec = _handover(tmp_path, d, "default", HOT + COOL, seat_idle=True, at_handover=True, config=cfg)
        assert dec == {"action": "refuse", "reason": "terms-not-acknowledged"}
    assert PS.env_for_active(d, config=NO_ACK) == {}
    assert PS.check_auto_switch(d, "default", True, datetime(2026, 11, 20), config=NO_ACK)["reason"] == \
        "terms-not-acknowledged"
    with pytest.raises(RuntimeError):
        PS._switch_decision(PS.enrolled_accounts(PS.load_state(d)), PS.pool_config(NO_ACK), "default",
                            PS.enrolled_accounts(PS.load_state(d))[1], seat_idle=True, at_handover=True)


def test_a_busy_seat_never_switches(tmp_path):
    d = _pool(tmp_path, "default", "work")
    dec = _handover(tmp_path, d, "default", HOT + COOL, seat_idle=False, at_handover=True, config=ACK)
    assert dec == {"action": "noop", "reason": "seat-busy"}


def test_only_a_handover_switches(tmp_path):
    d = _pool(tmp_path, "default", "work")
    dec = _handover(tmp_path, d, "default", HOT + COOL, seat_idle=True, at_handover=False, config=ACK)
    assert dec == {"action": "noop", "reason": "not-a-handover"}
    # the pane-text path records exhaustion but never moves the active account
    before = PS.load_state(d)["active"]
    dec = PS.check_auto_switch(d, "default", True, datetime(2026, 11, 20), config=ACK)
    assert dec["action"] == "defer" and dec["candidate"] == "work"
    assert PS.load_state(d)["active"] == before


def test_under_threshold_or_no_room_elsewhere_stays(tmp_path):
    d = _pool(tmp_path, "default", "work")
    stay = _handover(tmp_path, d, "default", _rows("default", 82, 10) + COOL, seat_idle=True,
                               at_handover=True, config=ACK)
    assert stay["action"] == "stay" and stay["reason"] == "current-warn"
    for other in (_rows("work", 90, 10), _rows("work", 10, 10, stale=True), []):
        dec = _handover(tmp_path, d, "default", HOT + other, seat_idle=True, at_handover=True, config=ACK)
        assert dec["action"] == "stay" and dec["reason"] == "no-account-below-threshold"


def test_disabled_pool_never_switches(tmp_path):
    d = _pool(tmp_path, "default", "work", enabled=False)
    assert _handover(tmp_path, d, "default", HOT + COOL, seat_idle=True, at_handover=True,
                               config=ACK)["reason"] == "disabled"


# ---- registry / readers ------------------------------------------------------------------------

def test_metering_targets_default_to_the_one_login(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert PS.metering_targets({}) == [("claude", "default", "~/.claude"), ("codex", "default", "~/.codex")]
    st = {"profiles": [{"id": "work", "config_dir": "/x/.claude-work", "enrolled": True},
                       {"id": "bad label", "config_dir": "/x/y", "enrolled": True},
                       {"id": "cx", "config_dir": "/x/.codex-2", "enrolled": True, "provider": "codex"}]}
    assert PS.metering_targets(st) == [("claude", "work", "/x/.claude-work"), ("codex", "cx", "/x/.codex-2")]


def test_projects_roots_cover_every_enrolled_config_dir(tmp_path, monkeypatch):
    default = tmp_path / "home-claude"
    (default / "projects").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(default))
    d = _pool(tmp_path, "default", "work")
    (tmp_path / ".claude-work" / "projects").mkdir(parents=True)
    assert PS.claude_projects_roots(d) == [os.path.expanduser("~/.claude/projects"), str(default / "projects"),
                                           str(tmp_path / ".claude-work" / "projects")]


def test_projects_roots_always_hold_the_home_claude_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "elsewhere"))
    assert PS.claude_projects_roots(str(tmp_path / "no-registry"))[0] == os.path.expanduser("~/.claude/projects")


def test_the_identity_checker_finds_a_transcript_in_another_account_dir(tmp_path, monkeypatch):
    """A switch is a handover: the successor's sid lives under the other account's projects dir,
    and sid_invariants must find it there rather than call it a false death."""
    import scripts.sid_invariants as SI
    monkeypatch.delenv("SID_PROJECTS", raising=False)
    default = tmp_path / "home-claude"
    (default / "projects" / "-repo").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(default))
    monkeypatch.setattr(SI, "PROJECTS_ROOT", default / "projects")
    monkeypatch.setattr(SI, "ORCH", tmp_path)
    _pool(tmp_path, "default", "work")
    t = tmp_path / ".claude-work" / "projects" / "-repo" / "abc-sid.jsonl"
    t.parent.mkdir(parents=True)
    t.write_text("{}\n")
    assert SI.find_transcript("abc-sid", codex_sessions_root=tmp_path / "none",
                              gemini_brain_root=tmp_path / "none") == str(t)
    assert SI.find_transcript("abc-sid", projects_root=default / "projects", codex_sessions_root=tmp_path / "none",
                              gemini_brain_root=tmp_path / "none") is None   # explicit root: unchanged


def test_profile_id_matches_the_usage_label(tmp_path):
    import scripts.usage_meter as UM
    for cfg, label in (("/h/.claude", "default"), ("/h/.claude-work", "work"), ("/h/.claude-spare/", "spare")):
        assert UM.account_label(cfg) == label


# ---- pass 2 (independent review) ---------------------------------------------------------------

def test_a_stale_or_unknown_window_is_never_room(tmp_path):
    """Review repro: a 5h 90 / wk 10; b 5h 82 fresh but wk 99 STALE -> must not switch to b."""
    d = _pool(tmp_path, "a", "b")
    rows = _rows("a", 90, 10) + _rows("b", 82, 10)[:1] + [
        {"provider": "claude", "account": "b", "window": "weekly", "used_pct": 99, "stale": True}]
    dec = _handover(tmp_path, d, "a", rows, seat_idle=True, at_handover=True, config=ACK)
    assert dec["action"] == "stay" and dec["reason"] == "no-account-below-threshold"
    # b with only a fresh 5 h (no weekly at all) is no room either
    dec = _handover(tmp_path, d, "a", _rows("a", 90, 10) + _rows("b", 10, 10)[:1], seat_idle=True,
                    at_handover=True, config=ACK)
    assert dec["action"] == "stay"
    # both fresh and under: room
    dec = _handover(tmp_path, d, "a", _rows("a", 90, 10) + _rows("b", 82, 10), seat_idle=True,
                    at_handover=True, config=ACK)
    assert dec["action"] == "switch" and dec["to"] == "b"


def test_a_switch_to_an_unprovisioned_account_refuses(tmp_path):
    d = _pool(tmp_path, "default", "work", provision=False)
    _provision(tmp_path, tmp_path / ".claude-default")
    (tmp_path / ".claude-work").mkdir()
    dec = _handover(tmp_path, d, "default", HOT + COOL, seat_idle=True, at_handover=True, config=ACK)
    assert dec["action"] == "refuse" and dec["reason"] == "target-not-provisioned"
    assert dec["missing"] == list(PS.FLEET_REQUIRED)
    # a COPY of settings.json is not the fleet's settings: still a gap
    _provision(tmp_path, tmp_path / ".claude-work")
    (tmp_path / ".claude-work" / "settings.json").unlink()
    (tmp_path / ".claude-work" / "settings.json").write_text("{}")
    dec = _handover(tmp_path, d, "default", HOT + COOL, seat_idle=True, at_handover=True, config=ACK)
    assert dec["missing"] == ["settings.json"]
    with pytest.raises(RuntimeError):
        PS._switch_decision(PS.enrolled_accounts(PS.load_state(d)), PS.pool_config(ACK), "default",
                            PS.enrolled_accounts(PS.load_state(d))[1], seat_idle=True, at_handover=True,
                            fleet_dir=str(_fleet(tmp_path)))


def test_arm_hooks_without_the_pool_module_is_loud_and_still_reads_the_registry(tmp_path, monkeypatch, capsys):
    import sys
    from scripts.lineage_daemon.wal import arm_hooks as AH
    _pool(tmp_path, "default", "work")
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    t = tmp_path / ".claude-work" / "projects" / "-repo" / "cid-123.jsonl"
    t.parent.mkdir(parents=True)
    t.write_text("{}\n")
    monkeypatch.setitem(sys.modules, "profile_switcher", None)      # the import now fails
    roots = AH.claude_projects_roots_or_registry()
    assert roots[0] == os.path.expanduser("~/.claude/projects")
    assert str(tmp_path / ".claude-work" / "projects") in roots
    assert "profile_switcher import failed" in capsys.readouterr().err
    assert AH.source_path_by_cid_glob("claude", "cid-123") == str(t)


def test_metering_targets_reads_the_login_ledger(tmp_path):
    """With orchestra_dir, a Claude account is metered where the switch's ledger says its login is now;
    no ledger = its registry dir; a "dead" row is not metered. Codex rows never read the ledger."""
    state = {"profiles": [{"id": "default", "config_dir": "~/.claude", "enrolled": True},
                          {"id": "work", "config_dir": str(tmp_path / ".claude-work"), "enrolled": True},
                          {"id": "gone", "config_dir": str(tmp_path / ".claude-gone"), "enrolled": True}]}
    claude = lambda out: [t for t in out if t[0] == "claude"]
    assert claude(PS.metering_targets(state, orchestra_dir=str(tmp_path))) == [
        ("claude", "default", "~/.claude"), ("claude", "work", str(tmp_path / ".claude-work")),
        ("claude", "gone", str(tmp_path / ".claude-gone"))]
    vault = tmp_path / "state" / "account-vault" / "default"
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "account_locations.json").write_text(json.dumps({"accounts": {
        "work": {"where": "shared", "path": str(tmp_path / "fleet-home" / ".credentials.json")},
        "default": {"where": "vault", "path": str(vault / ".credentials.json")},
        "gone": {"where": "dead"},
        "../bad": {"where": "shared", "path": "/etc/x"}}}))
    assert claude(PS.metering_targets(state, orchestra_dir=str(tmp_path))) == [
        ("claude", "default", str(vault)), ("claude", "work", str(tmp_path / "fleet-home"))]


def test_account_holding_names_the_holder_of_a_config_dir(tmp_path):
    import scripts.usage_meter as UM
    assert UM.login_ledger(tmp_path) == {}
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "account_locations.json").write_text("not json")
    assert UM.login_ledger(tmp_path) == {}
    home = tmp_path / "fleet-home"
    (tmp_path / "state" / "account_locations.json").write_text(json.dumps({"accounts": {
        "work": {"where": "shared", "path": str(home / ".credentials.json")},
        "spare": {"where": "vault", "path": str(home / ".credentials.json")}}}))
    assert UM.account_holding(str(home), tmp_path) == "work"
    assert UM.account_holding(str(tmp_path / "elsewhere"), tmp_path) is None
