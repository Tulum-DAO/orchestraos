"""Switch follows swap (B): after a committed blue-green swap the beat launches a detached follow, which stops a
headless root's old supervisor, confirms it gone, then re-adopts its green when fresh or holds it as a TUI with a
pending_fresh_green marker; and a death swap promotes the sid a cold-spawned green wrote to state/wal/<alias>.sid.

Every path is fenced: the data dir is tmp_path, the supervisor CLI, the detached adopt and the gm notice are replaced,
and transcripts live under a temp CLAUDE_CONFIG_DIR. Nothing touches tmux, mail or a real seat.
"""
import fcntl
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
    r.orch, r.sup, r.launched, r.mail = orch, [], [], []
    r.alive, r.hold, r.stubborn, r.status_timeout, r.adopt_rc = False, None, False, False, 0
    clock = [0.0]

    def up():
        """The old supervisor runs: it holds its own lock (a real flock) and its pid is alive."""
        d = HF.HS.seat_dir(ROOT, orch)
        d.mkdir(parents=True, exist_ok=True)
        r.hold = open(d / "lock", "a+")
        fcntl.flock(r.hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r.alive = True

    def down():
        if r.hold is not None:
            r.hold.close()
            r.hold = None
        r.alive = False

    def status(seat, orch_dir=None):
        if r.status_timeout or not r.alive:
            raise HF.HS.SupervisorDown(seat)
        return {"ok": True, "session_id": "retired-blue", "supervisor_pid": 4242}

    def sup(orch_dir, *a):
        r.sup.append(a)
        if a[0] == "stop" and not r.stubborn:
            down()                                   # the supervisor exits: lock released, pid gone
        return type("P", (), {"returncode": 0})()

    def run_adopt(root, gid, orch_dir, lock_fd=None):
        assert not r.alive and r.hold is None, "no adopt while the old supervisor still runs"
        r.launched.append((root, gid, orch_dir))
        return r.adopt_rc
    monkeypatch.setattr(HF.HS, "status", status)
    monkeypatch.setattr(HF, "_sup", sup)
    monkeypatch.setattr(HF, "_pid_alive", lambda pid: r.alive)
    monkeypatch.setattr(HF, "_sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(HF, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(HF, "_run_adopt", run_adopt)
    monkeypatch.setattr(HF, "_mail_gm", lambda orch_dir, subject, body: r.mail.append((subject, body)) or True)
    r.up, r.down = up, down

    def headless(on=True):
        HF.HS.set_switch(ROOT, on, runtime="claude", by="test", orch_dir=orch)
        if on:
            up()
    r.headless = headless
    r.switch = lambda: HF.HS.load_switch(orch_dir=orch).get(ROOT, {}).get("headless")
    r.follow = lambda sid, gid=GEN_ID: HF.follow(ROOT, {"generation": 7, "session_id": sid}, gid, orch,
                                                 log=lambda m: None)
    yield r
    down()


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
    assert argv[1].endswith("headless_adopt.py") and argv[2:] == [ROOT, "--generation", "42", "--by", "swap-readopt", "--timeout", "3000"]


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
    assert rig.follow("full-green", gid=41) == "held"
    assert HF.read_marker(ROOT, rig.orch)["generation_id"] == 41
    assert rig.alive is False                        # stopped by the first follow: gone by the next swap
    _transcript(monkeypatch, tmp_path, "fresh-green", 40_000)
    assert rig.follow("fresh-green", gid=42) == "adopt"
    assert rig.launched == [(ROOT, 42, rig.orch)] and rig.sup == [("stop", ROOT)]
    assert HF.read_marker(ROOT, rig.orch) is None, "the adopting generation owns the marker and clears it"
    assert len(rig.mail) == 1


def test_a_marker_with_no_generation_is_cleared_by_an_adopt(rig, monkeypatch, tmp_path):
    HF.marker_path(ROOT, rig.orch).parent.mkdir(parents=True, exist_ok=True)
    HF.marker_path(ROOT, rig.orch).write_text(json.dumps({"generation_id": None}))   # the lookup failed back then
    _transcript(monkeypatch, tmp_path, "fresh-green", 40_000)

    def adopt_after_a_null_marker(root, gid, orch_dir, lock_fd=None):
        HF.marker_path(ROOT, rig.orch).write_text(json.dumps({"generation_id": None}))
        return 0
    monkeypatch.setattr(HF, "_run_adopt", adopt_after_a_null_marker)
    assert rig.follow("fresh-green") == "adopt"
    assert HF.read_marker(ROOT, rig.orch) is None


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
    monkeypatch.setattr(HF, "_run_adopt", lambda *a, **k: (_ for _ in ()).throw(OSError("no python")))
    assert rig.follow("green-sid") == "failed"
    assert len(rig.mail) == 1 and "adopt" in rig.mail[0][0] and "OSError" in rig.mail[0][1]
    assert HF.read_marker(ROOT, rig.orch)["generation_id"] == GEN_ID


@pytest.mark.parametrize("rc", [9, 3, "timeout"])
def test_an_adopt_that_exits_nonzero_keeps_the_marker_and_mails_once(rig, monkeypatch, tmp_path, rc):
    rig.headless()
    (HF.marker_path(ROOT, rig.orch)).write_text(json.dumps({"generation_id": 40}))   # an earlier held swap
    _transcript(monkeypatch, tmp_path, "green-sid", 90_000)
    rig.adopt_rc = rc
    assert rig.follow("green-sid") == "failed"
    assert rig.launched == [(ROOT, GEN_ID, rig.orch)]
    assert HF.read_marker(ROOT, rig.orch)["generation_id"] == GEN_ID, "only an adopt that succeeds clears it"
    assert len(rig.mail) == 1 and f"exited {rc}" in rig.mail[0][1] and ROOT in rig.mail[0][0]
    assert rig.follow("green-sid") == "failed" and len(rig.mail) == 1


def test_a_slow_but_alive_supervisor_is_never_taken_as_gone(rig, monkeypatch, tmp_path):
    # its socket times out, but it still holds its lock: the stop is still sent, and nothing adopts
    rig.headless()
    rig.status_timeout, rig.stubborn = True, True
    _transcript(monkeypatch, tmp_path, "green-sid", 90_000)
    assert rig.follow("green-sid") == "failed"
    assert rig.sup == [("stop", ROOT)], "a status timeout never skips the stop"
    assert rig.launched == [] and len(rig.mail) == 1 and "still-alive" in rig.mail[0][0]


def test_a_supervisor_whose_pid_lives_on_after_its_lock_is_free_is_not_gone(rig, monkeypatch, tmp_path):
    rig.headless()
    monkeypatch.setattr(HF, "_pid_alive", lambda pid: pid == 4242)   # the lock goes, the reported pid does not
    _transcript(monkeypatch, tmp_path, "green-sid", 90_000)
    monkeypatch.setattr(HF, "_run_adopt", lambda *a, **k: pytest.fail("adopted while the old pid lives"))
    assert rig.follow("green-sid") == "failed" and "still-alive" in rig.mail[0][0]


def test_a_second_follow_for_the_same_root_exits(rig, monkeypatch, tmp_path):
    rig.headless()
    d = HF.HS.seat_dir(ROOT, rig.orch)
    with open(d / "follow.lock", "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert rig.follow("green-sid") == "busy"
    assert rig.sup == [] and rig.launched == [] and rig.switch() is True
    assert HF.read_marker(ROOT, rig.orch) is not None and len(rig.mail) == 1 and "busy" in rig.mail[0][0]


def test_an_exception_after_the_switch_off_writes_the_marker_and_mails_once(rig, monkeypatch, tmp_path):
    rig.headless()
    monkeypatch.setattr(HF, "tokens", lambda sid: 1 / 0)
    assert rig.follow("green-sid") == "failed"
    assert rig.switch() is False and HF.read_marker(ROOT, rig.orch)["generation_id"] == GEN_ID
    assert len(rig.mail) == 1 and "exception" in rig.mail[0][0] and "ZeroDivisionError" in rig.mail[0][1]


def test_a_failed_mail_is_tried_again_by_the_next_follow(rig, monkeypatch, tmp_path):
    rig.headless()
    rig.stubborn = True
    sent = []
    monkeypatch.setattr(HF, "_mail_gm", lambda orch_dir, subject, body: False)        # msg_store down
    assert rig.follow("green-sid") == "failed"
    monkeypatch.setattr(HF, "_mail_gm", lambda orch_dir, subject, body: sent.append(subject) or True)
    assert rig.follow("green-sid") == "failed"
    assert len(sent) == 1 and "still-alive" in sent[0]


def test_a_persons_switch_off_clears_the_marker_and_the_follows_own_does_not(rig, monkeypatch, tmp_path):
    import seat_supervisor as SS
    rig.headless()
    rig.stubborn = True
    assert rig.follow("green-sid") == "failed"
    assert rig.switch() is False and HF.read_marker(ROOT, rig.orch) is not None, "the follow's switch-off keeps it"
    monkeypatch.setenv("ORCHESTRA_DIR", str(rig.orch))
    monkeypatch.setenv("ORCH_DIR", str(rig.orch))
    assert SS.main(["switch", "off", ROOT, "--by", "shaw"]) == 0
    assert HF.read_marker(ROOT, rig.orch) is None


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


def test_the_marker_is_written_before_the_switch_goes_off(rig, monkeypatch, tmp_path):
    # a kill after the switch-off must still leave the seat to the next fresh green
    rig.headless()
    seen, real = [], HF.HS.set_switch
    monkeypatch.setattr(HF.HS, "set_switch", lambda seat, on, **k: seen.append(
        (on, HF.read_marker(ROOT, rig.orch))) or real(seat, on, **k))
    _transcript(monkeypatch, tmp_path, "green-sid", 90_000)
    assert rig.follow("green-sid") == "adopt"
    assert seen and seen[0][0] is False and seen[0][1]["generation_id"] == GEN_ID
    assert HF.read_marker(ROOT, rig.orch) is None, "rc 0 clears it"


def test_an_adopt_that_succeeds_keeps_a_newer_followers_marker(rig, monkeypatch, tmp_path):
    rig.headless()
    _transcript(monkeypatch, tmp_path, "green-sid", 90_000)

    def adopt_while_a_newer_follow_marks(root, gid, orch_dir, lock_fd=None):
        HF._write_marker(ROOT, rig.orch, 43)         # a later swap's follow gave up waiting and marked its green
        return 0
    monkeypatch.setattr(HF, "_run_adopt", adopt_while_a_newer_follow_marks)
    assert rig.follow("green-sid") == "adopt"
    assert HF.read_marker(ROOT, rig.orch)["generation_id"] == 43


def test_a_queued_follow_waits_for_the_running_one_then_does_the_work(rig, monkeypatch, tmp_path):
    rig.headless()
    _transcript(monkeypatch, tmp_path, "green-sid", 90_000)
    held = open(HF.HS.seat_dir(ROOT, rig.orch) / "follow.lock", "a+")
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    monkeypatch.setattr(HF, "_sleep", lambda s: held.close())      # the running follow finishes while this one waits
    assert rig.follow("green-sid") == "adopt"
    assert rig.launched == [(ROOT, GEN_ID, rig.orch)] and rig.mail == []


def test_a_queued_follow_whose_green_is_no_longer_canonical_exits_quietly(rig, monkeypatch, tmp_path):
    rig.headless()
    _transcript(monkeypatch, tmp_path, "green-sid", 90_000)
    monkeypatch.setattr(HF.HS, "canonical_generation_id", lambda seat, orch_dir=None: 43)
    assert rig.follow("green-sid") == "superseded"
    assert rig.sup == [] and rig.launched == [] and rig.mail == [] and rig.switch() is True


def test_a_follow_that_waited_too_long_but_is_superseded_exits_quietly(rig, monkeypatch, tmp_path):
    rig.headless()
    HF._write_marker(ROOT, rig.orch, 43)              # the newer follow that holds the lock marked its own green
    monkeypatch.setattr(HF.HS, "canonical_generation_id", lambda seat, orch_dir=None: 43)
    with open(HF.HS.seat_dir(ROOT, rig.orch) / "follow.lock", "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert rig.follow("green-sid") == "superseded"
    assert HF.read_marker(ROOT, rig.orch)["generation_id"] == 43 and rig.mail == [] and rig.sup == []


def test_the_adopt_holds_the_follow_lock_for_as_long_as_it_lives(monkeypatch, tmp_path):
    import subprocess
    import time as _t
    d = tmp_path / "seat"
    d.mkdir()
    monkeypatch.setattr(HF, "adopt_argv", lambda root, gid: [sys.executable, "-c", "import time; time.sleep(3)"])
    monkeypatch.setattr(HF, "ADOPT_TIMEOUT_S", 0)
    monkeypatch.setattr(HF, "ADOPT_WAIT_MARGIN_S", 0.3)
    with open(d / "follow.lock", "a+") as mine:
        fcntl.flock(mine, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert HF._run_adopt(ROOT, GEN_ID, tmp_path, lock_fd=mine.fileno()) == "timeout"
    # the follow gave up on the adopt and let go of its own descriptor: the still-running adopt keeps the lock
    with open(d / "follow.lock", "a+") as other:
        with pytest.raises(OSError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        deadline = _t.monotonic() + 15
        while True:                                  # the stand-in adopt exits on its own: the lock comes free
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                assert _t.monotonic() < deadline, "the stand-in adopt never let go"
                _t.sleep(0.2)


def test_pid_alive_reads_proc(tmp_path):
    import subprocess
    assert HF._pid_alive(os.getpid()) is True
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()                                     # reaped: the pid is gone
    assert HF._pid_alive(child.pid) is False


def test_a_timed_out_adopt_is_left_running_never_killed(monkeypatch, tmp_path):
    import subprocess
    calls = []

    class P:
        def __init__(self, argv, **kw):
            calls.append(("start", argv, kw.get("start_new_session")))

        def wait(self, timeout=None):
            calls.append(("wait", timeout))
            raise subprocess.TimeoutExpired("adopt", timeout)

        def kill(self):
            calls.append(("kill",))
        terminate = kill
    monkeypatch.setattr(HF.subprocess, "Popen", P)
    assert HF._run_adopt(ROOT, GEN_ID, tmp_path) == "timeout"
    assert calls[0][2] is True and calls[0][1][-2:] == ["--timeout", str(HF.ADOPT_TIMEOUT_S)]
    assert calls[1] == ("wait", HF.ADOPT_TIMEOUT_S + HF.ADOPT_WAIT_MARGIN_S) and len(calls) == 2, "never killed"
    assert HF.ADOPT_WAIT_MARGIN_S >= 300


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
        return type("O", (), {"status": self.status, "swap_id": 1, "green_generation_id": getattr(self, "gid", 7)})()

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


def test_an_outcome_with_green_generation_id_0_looks_the_green_up_by_its_number(tmp_path):
    import sqlite3
    wal = _wal(tmp_path)
    c = sqlite3.connect(tmp_path / "orch" / "state" / "orchestra-registry.db")
    c.executescript("CREATE TABLE generations (id INTEGER PRIMARY KEY, root TEXT, generation INT, session_id TEXT);"
                    "INSERT INTO generations VALUES (41, 'ios-watch-dev', 6, 'a'), (42, 'ios-watch-dev', 7, NULL);")
    c.commit()
    c.close()
    seams, got = _Seams(), []
    seams.gid = 0                                    # the real seams' outcome carries 0
    _arm(wal, seams, follow=lambda *a: got.append(a)).beat(_death_obs())
    assert got and got[0][2] == 42


@pytest.mark.parametrize("reason", ["effects-incomplete", "swap-timeout"])
def test_a_drained_completion_launches_the_follow(tmp_path, reason):
    from lineage_daemon.wal import bg_complete
    wal = _wal(tmp_path)
    (wal / f"{ROOT}-g7.sid").write_text("green-sid-7\n")
    BgStateStore(str(wal), ROOT).write_state("DEGRADED", reason=reason)
    got = []
    seams = type("S", (), {"reap": lambda self, root, blue: None})()
    out = bg_complete.complete_swap(ROOT, wal_dir=str(wal), seams=seams, blue_generation_id=6,
                                    expected_green_generation=7, canonical_reader=lambda o, r: 7,
                                    follow_fn=lambda *a: got.append(a))
    assert out["state"] == "DRAINED"
    assert got == [(ROOT, {"generation": 7, "session_id": "green-sid-7"}, None, str(tmp_path / "orch"))]


def test_a_completion_that_does_not_drain_does_not_follow(tmp_path):
    from lineage_daemon.wal import bg_complete
    wal = _wal(tmp_path)
    BgStateStore(str(wal), ROOT).write_state("DEGRADED", reason="effects-incomplete")
    got = []
    seams = type("S", (), {"reap": lambda self, root, blue: None})()
    out = bg_complete.complete_swap(ROOT, wal_dir=str(wal), seams=seams, blue_generation_id=6,
                                    expected_green_generation=7, canonical_reader=lambda o, r: 6,
                                    follow_fn=lambda *a: got.append(a))
    assert out["state"] == "RETIRE_PENDING" and got == []


def test_an_uncommitted_effects_outcome_does_not_follow(tmp_path):
    got = []
    _arm(_wal(tmp_path), _Seams(status="effects-incomplete"), follow=lambda *a: got.append(a)).beat(_death_obs())
    assert got == []
