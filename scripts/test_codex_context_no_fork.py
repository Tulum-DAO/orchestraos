"""codex_context._codex_pid_under reads children from /proc, never forks pgrep.

B1 (gm carry list 2026-12-01): every status sweep walked each codex pane with `pgrep -P` (one fork per
pane plus one per child), ~28 forks/min. The walk now reads /proc/<pid>/task/*/children, the same
way #779 fixed the beat. Each test starts its own "pane" process (a bash in a new session) holding a
real process tree, and fails if the walk calls subprocess.run (the only way this module spawns).
"""
import os
import signal
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import codex_context as CC  # noqa: E402


def _argv0(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().split(b"\x00")[0].decode(errors="replace")
    except OSError:
        return ""


def _wait_for(pred, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.05)
    return pred()


def _ppid(pid):
    """Parent pid from /proc/<pid>/stat (independent of the code under test)."""
    with open(f"/proc/{pid}/stat") as f:
        return int(f.read().rsplit(")", 1)[1].split()[1])


def _codex_below(pid, depth=2):
    """Every codex pid within `depth` levels under pid (fixture readiness only)."""
    found, level = [], [pid]
    for _ in range(depth):
        level = [k for p in level for k in CC._child_pids(p)]
        found += [k for k in level if _argv0(k).rsplit("/", 1)[-1] == "codex"]
    return found


@pytest.fixture
def pane():
    """Start a pane shell running `script`; wait until `want` codex processes exist under it."""
    procs = []

    def start(script, want):
        p = subprocess.Popen(["bash", "-c", script + "\nwait"], start_new_session=True)
        procs.append(p)
        assert _wait_for(lambda: len(_codex_below(p.pid)) == want), "fixture: codex tree never appeared"
        return p.pid

    yield start
    for p in procs:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.wait(timeout=5)


@pytest.fixture
def no_fork(monkeypatch):
    calls = []
    real_run = subprocess.run

    def guard(args, *a, **k):
        calls.append(list(args) if isinstance(args, (list, tuple)) else args)
        return real_run(args, *a, **k)

    monkeypatch.setattr(CC.subprocess, "run", guard)
    return calls


def test_direct_child_found_without_fork(pane, no_fork):
    pid = pane("exec -a /opt/bin/codex sleep 30 &", 1)
    no_fork.clear()
    got = CC._codex_pid_under(pid)
    assert got and _ppid(got) == pid and _argv0(got) == "/opt/bin/codex"
    assert no_fork == []


def test_grandchild_under_bash_wrapper_found_without_fork(pane, no_fork):
    pid = pane('bash -c "exec -a codex sleep 30 & wait" &', 1)
    no_fork.clear()
    got = CC._codex_pid_under(pid)
    assert got and _argv0(got) == "codex"
    assert _ppid(_ppid(got)) == pid and _ppid(got) != pid, "codex must be a grandchild of the pane"
    assert no_fork == []


def test_two_codex_children_fail_closed(pane, no_fork):
    pid = pane("exec -a codex sleep 30 &\nexec -a codex sleep 30 &", 2)
    no_fork.clear()
    assert CC._codex_pid_under(pid) is None
    assert no_fork == []


def test_child_pids_of_gone_pid_is_empty(no_fork):
    p = subprocess.Popen(["true"])
    p.wait(timeout=5)
    assert CC._child_pids(p.pid) == []
    assert no_fork == []


def test_child_pids_are_unique(monkeypatch, tmp_path):
    # The same child listed in two task files (it moved threads mid-read) counts once.
    for t in ("1", "2"):
        d = tmp_path / t
        d.mkdir()
        (d / "children").write_text("42 43 ")
    monkeypatch.setattr(CC.glob, "glob", lambda pat: [str(tmp_path / "1" / "children"),
                                                      str(tmp_path / "2" / "children")])
    assert CC._child_pids(7) == [42, 43]


def test_pgrep_fallback_only_without_children_file(pane, monkeypatch, no_fork):
    # A kernel without CONFIG_PROC_CHILDREN has no task/*/children file: a live pid falls back to pgrep.
    pid = pane("exec -a codex sleep 30 &", 1)
    kid = _codex_below(pid)[0]
    monkeypatch.setattr(CC.glob, "glob", lambda pat: [])
    no_fork.clear()
    assert CC._child_pids(pid) == [kid]
    assert no_fork and no_fork[0][:2] == ["pgrep", "-P"]
