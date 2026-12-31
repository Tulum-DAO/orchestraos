"""Switch follows swap (B): after a committed blue-green swap the beat launches a detached follow, which stops a
headless root's old supervisor, confirms it gone, then re-adopts its green when fresh or holds it as a TUI with a
pending_fresh_green marker; and a death swap promotes the sid a cold-spawned green wrote to state/wal/<alias>.sid.

Every path is fenced: the data dir is tmp_path, the supervisor CLI, the detached adopt and the gm notice are replaced,
and transcripts live under a temp CLAUDE_CONFIG_DIR. Nothing touches tmux, mail or a real seat.
"""
import json
import os
import sys

import pytest

_SCRIPTS = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for p in (_SCRIPTS, os.path.dirname(_SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)
from lineage_daemon.wal import headless_follow as HF  # noqa: E402
from lineage_daemon.wal.bg_arm import BgArm  # noqa: E402
from lineage_daemon.wal.bg_state import BgStateStore  # noqa: E402

ROOT = "ios-watch-dev"
GEN_ID = 42


def _transcript(monkeypatch, tmp_path, sid, tokens):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    d = tmp_path / "claude" / "projects" / "-repo"
    d.mkdir(parents=True, exist_ok=True)
    usage = {"input_tokens": 10, "cache_read_input_tokens": tokens - 10, "cache_creation_input_tokens": 0}
    (d / f"{sid}.jsonl").write_text(
        json.dumps({"type": "assistant", "message": {"usage": usage}}) + "\n"
        + json.dumps({"type": "assistant", "isSidechain": True, "message": {"usage": {"input_tokens": 1}}}) + "\n")


@pytest.fixture
def rig(monkeypatch, tmp_path):
    orch = tmp_path / "orch"
    (orch / "state").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    r = type("Rig", (), {})()
    r.orch, r.sup, r.launched, r.mail, r.status_up, r.stubborn = orch, [], [], [], True, False
    clock = [0.0]

    def status(seat, orch_dir=None):
        if not r.status_up:
            raise HF.HS.SupervisorDown(seat)
        return {"ok": True, "session_id": "retired-blue"}

    def sup(orch_dir, *a):
        r.sup.append(a)
        if a[0] == "stop" and not r.stubborn:
            r.status_up = False                      # the supervisor exits: its socket stops answering
        return type("P", (), {"returncode": 0})()

    def launch_adopt(root, gid, orch_dir):
        assert not r.status_up, "no adopt while the old supervisor still answers"
        r.launched.append((root, gid, orch_dir))
    monkeypatch.setattr(HF.HS, "status", status)
    monkeypatch.setattr(HF, "_sup", sup)
    monkeypatch.setattr(HF, "_sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(HF, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(HF, "_launch_adopt", launch_adopt)
    monkeypatch.setattr(HF, "_mail_gm", lambda orch_dir, subject, body: r.mail.append((subject, body)))
    r.headless = lambda on=True: HF.HS.set_switch(ROOT, on, runtime="claude", by="test", orch_dir=orch)
    r.switch = lambda: HF.HS.load_switch(orch_dir=orch).get(ROOT, {}).get("headless")
    r.follow = lambda sid: HF.follow(ROOT, {"generation": 7, "session_id": sid}, GEN_ID, orch, log=lambda m: None)
    return r


def test_a_headless_root_with_a_fresh_green_stops_the_old_supervisor_and_adopts_keyed_to_the_generation(
        rig, monkeypatch, tmp_path):
    rig.headless()
    _transcript(monkeypatch, tmp_path, "green-sid", 90_000)
    assert rig.follow("green-sid") == "adopt"
    assert rig.sup == [("stop", ROOT)], "the old supervisor is stopped, no --tui (the retired sid is not resumed)"
    assert rig.launched == [(ROOT, GEN_ID, rig.orch)]
    assert rig.switch() is False, "off until headless_adopt switches it on after its own checks"
    assert HF.read_marker(ROOT, rig.orch) is None and rig.mail == []
    argv = HF.adopt_argv(ROOT, GEN_ID)
    assert argv[1].endswith("headless_adopt.py") and argv[2:] == [ROOT, "--generation", "42", "--by", "swap-readopt"]


@pytest.mark.parametrize("tokens", [200_000, None])
def test_a_full_or_unknown_green_is_held_as_tui_with_a_marker_and_one_gm_line(rig, monkeypatch, tmp_path, tokens):
    rig.headless()
    if tokens is not None:
        _transcript(monkeypatch, tmp_path, "green-sid", tokens)
    assert rig.follow("green-sid") == "held"
    assert rig.sup == [("stop", ROOT)] and rig.launched == []
    assert rig.switch() is False
    assert HF.read_marker(ROOT, rig.orch)["generation_id"] == GEN_ID
    assert len(rig.mail) == 1 and ROOT in rig.mail[0][0]


def test_a_root_that_is_not_headless_and_has_no_marker_is_left_alone(rig, monkeypatch, tmp_path):
    rig.headless(False)
    _transcript(monkeypatch, tmp_path, "green-sid", 90_000)
    assert rig.follow("green-sid") == "skip"
    assert rig.sup == [] and rig.launched == [] and rig.mail == []
    assert HF.read_marker(ROOT, rig.orch) is None and rig.switch() is False


def test_a_held_root_is_adopted_by_the_next_swap_with_a_fresh_green(rig, monkeypatch, tmp_path):
    rig.headless()
    _transcript(monkeypatch, tmp_path, "full-green", 260_000)
    assert rig.follow("full-green") == "held"
    rig.status_up = False                            # the old supervisor is gone by the next swap
    _transcript(monkeypatch, tmp_path, "fresh-green", 40_000)
    assert rig.follow("fresh-green") == "adopt"
    assert rig.launched == [(ROOT, GEN_ID, rig.orch)] and rig.sup == [("stop", ROOT)]
    assert HF.read_marker(ROOT, rig.orch) is None and len(rig.mail) == 1


def test_a_stop_that_never_confirms_adopts_nothing_and_mails_gm_once(rig, monkeypatch, tmp_path):
    rig.headless()
    rig.stubborn = True                              # stop is sent, but the old supervisor keeps answering
    _transcript(monkeypatch, tmp_path, "green-sid", 90_000)
    assert rig.follow("green-sid") == "failed"
    assert rig.launched == [], "two supervisors on one seat must never happen"
    assert len(rig.mail) == 1 and "still-alive" in rig.mail[0][0]
    assert HF.read_marker(ROOT, rig.orch)["generation_id"] == GEN_ID, "a later fresh green retries"
    assert rig.follow("green-sid") == "failed"       # the same swap's follow run again: no second mail
    assert len(rig.mail) == 1 and rig.launched == []


def test_an_adopt_that_cannot_launch_mails_gm_once_and_keeps_the_marker(rig, monkeypatch, tmp_path):
    rig.headless()
    _transcript(monkeypatch, tmp_path, "green-sid", 90_000)
    monkeypatch.setattr(HF, "_launch_adopt", lambda *a: (_ for _ in ()).throw(OSError("no python")))
    assert rig.follow("green-sid") == "failed"
    assert len(rig.mail) == 1 and "adopt-launch" in rig.mail[0][0]
    assert HF.read_marker(ROOT, rig.orch)["generation_id"] == GEN_ID


def test_launch_starts_the_follow_detached_and_only_for_a_root_it_concerns(rig, monkeypatch):
    popen = []
    monkeypatch.setattr(HF.subprocess, "Popen", lambda argv, **kw: popen.append((argv, kw)))
    assert HF.launch(ROOT, {"generation": 7, "session_id": "g"}, GEN_ID, rig.orch) == "skip" and popen == []
    rig.headless()
    assert HF.launch(ROOT, {"generation": 7, "session_id": "g"}, GEN_ID, rig.orch) == "launched"
    argv, kw = popen[0]
    assert argv[1].endswith("headless_follow.py") and argv[2:] == [
        ROOT, "--orch-dir", str(rig.orch), "--green-generation", "7", "--green-generation-id", "42", "--green-sid", "g"]
    assert kw["start_new_session"] is True and kw["stdin"] is HF.subprocess.DEVNULL
    assert (rig.orch / "logs" / "headless-follow.log").exists()
    assert rig.sup == [] and rig.launched == [], "the launch itself stops and adopts nothing"


def test_the_cli_runs_the_follow_with_its_arguments(monkeypatch, tmp_path):
    got = []
    monkeypatch.setattr(HF, "follow", lambda *a: got.append(a) or "skip")
    assert HF.main([ROOT, "--orch-dir", str(tmp_path), "--green-generation", "7", "--green-generation-id", "42",
                    "--green-sid", "g"]) == 0
    assert got == [(ROOT, {"generation": 7, "session_id": "g"}, 42, str(tmp_path))]


def test_the_green_generation_id_is_looked_up_by_its_number(tmp_path):
    import sqlite3
    (tmp_path / "state").mkdir()
    c = sqlite3.connect(tmp_path / "state" / "orchestra-registry.db")
    c.executescript("CREATE TABLE generations (id INTEGER PRIMARY KEY, root TEXT, generation INT, session_id TEXT);"
                    "INSERT INTO generations VALUES (40, 'ios-watch-dev', 6, 'a'), (42, 'ios-watch-dev', 7, 'b'),"
                    "(43, 'other', 7, 'c');")
    c.commit()
    c.close()
    assert HF.green_generation_id(tmp_path, ROOT, 7) == 42
    assert HF.green_generation_id(tmp_path, ROOT, 9) is None and HF.green_generation_id(tmp_path / "x", ROOT, 7) is None


# --- bg_arm: the death-path sid and the post-commit hook ----------------------------------------------------------

class _Seams:
    def __init__(self, status="complete"):
        self.calls, self.status = [], status

    def register_provisional(self, root, alias, generation=None, model=None):
        self.calls.append(("register_provisional",))

    def project_now(self, root):
        self.calls.append(("project_now",))

    def spawn(self, root, alias):
        self.calls.append(("spawn", alias))

    def hydrate(self, root, alias, since_seq):
        self.calls.append(("hydrate",))

    def swap(self, root, green, blue_generation_id):
        self.calls.append(("swap", dict(green)))
        return type("O", (), {"status": self.status, "swap_id": 1, "green_generation_id": 7})()

    def reap(self, root, blue):
        self.calls.append(("reap",))


def _arm(wal, seams, follow=None):
    (wal / f"{ROOT}.bg_enabled").write_text("")
    return BgArm(str(wal), ROOT, seams=seams, blue_wal_event_count_fn=lambda: 1, cutover_active=lambda: True,
                 headless_follow_fn=follow or (lambda *a: "skip"))


def _death_obs():
    return {"root": ROOT, "runtime": "claude", "ctx_pct": 0.05, "death": "oom", "ceiling_calibrated": True,
            "blue_generation_id": 6, "green": {"generation": 7, "model": "sample-model"}}


def _wal(tmp_path):
    wal = tmp_path / "orch" / "state" / "wal"
    wal.mkdir(parents=True)
    return wal


def test_a_death_swap_promotes_the_sid_the_cold_spawned_green_wrote(tmp_path, capsys):
    wal = _wal(tmp_path)
    (wal / f"{ROOT}-g7.sid").write_text("green-sid-0001\n")
    seams = _Seams()
    _arm(wal, seams).beat(_death_obs())
    swapped = [c[1] for c in seams.calls if c[0] == "swap"]
    assert swapped and swapped[0]["session_id"] == "green-sid-0001"
    assert "green-sid-from-file" in capsys.readouterr().out


def test_a_death_swap_with_no_sid_file_is_unchanged(tmp_path, capsys):
    seams = _Seams()
    _arm(_wal(tmp_path), seams).beat(_death_obs())
    swapped = [c[1] for c in seams.calls if c[0] == "swap"]
    assert swapped and "session_id" not in swapped[0]
    assert "green-sid-from-file" not in capsys.readouterr().out


def test_a_committed_swap_hands_the_green_to_the_follow_and_a_follow_failure_never_fails_it(tmp_path):
    wal = _wal(tmp_path)
    got = []
    _arm(wal, _Seams(), follow=lambda *a: got.append(a) or 1 / 0).beat(_death_obs())
    assert got == [(ROOT, {"generation": 7, "model": "sample-model"}, 7, str(tmp_path / "orch"))]
    assert BgStateStore(str(wal), ROOT).read()["state"] == "DRAINED"


def test_the_beat_launches_the_follow_detached_and_never_runs_it_inline(tmp_path, monkeypatch):
    wal = _wal(tmp_path)
    orch = tmp_path / "orch"
    HF.HS.set_switch(ROOT, True, runtime="claude", by="test", orch_dir=orch)
    popen, inline = [], []
    monkeypatch.setattr(HF.subprocess, "Popen", lambda argv, **kw: popen.append((argv, kw)))
    monkeypatch.setattr(HF, "follow", lambda *a, **k: inline.append(a))
    (wal / f"{ROOT}.bg_enabled").write_text("")
    BgArm(str(wal), ROOT, seams=_Seams(), blue_wal_event_count_fn=lambda: 1,
          cutover_active=lambda: True).beat(_death_obs())
    assert inline == [], "the beat never waits on a supervisor"
    assert len(popen) == 1 and popen[0][1]["start_new_session"] is True
    assert popen[0][0][2:4] == [ROOT, "--orch-dir"] and "--green-generation-id" in popen[0][0]
    assert BgStateStore(str(wal), ROOT).read()["state"] == "DRAINED"


def test_an_uncommitted_effects_outcome_does_not_follow(tmp_path):
    got = []
    _arm(_wal(tmp_path), _Seams(status="effects-incomplete"), follow=lambda *a: got.append(a)).beat(_death_obs())
    assert got == []
