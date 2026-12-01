"""codex_context._codex_pid_under reads children from /proc, never forks pgrep.

B1 (gm carry list 2026-12-01): every status sweep walked each codex pane with `pgrep -P` (one fork per
pane plus one per child), ~28 forks/min. The walk now reads /proc/<pid>/task/*/children, the same
way #779 fixed the beat. These tests run real process trees under the test process and fail if any
subprocess is spawned during the walk.
"""
import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import codex_context as CC  # noqa: E402


def _spawn(cmd):
    return subprocess.Popen(["bash", "-c", cmd])


def _wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.05)
    return pred()


def _comm(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().split(b"\x00")[0].decode(errors="replace")
    except OSError:
        return ""


@pytest.fixture
def no_fork(monkeypatch):
    calls = []
    real_run = subprocess.run

    def guard(args, *a, **k):
        calls.append(list(args) if isinstance(args, (list, tuple)) else args)
        return real_run(args, *a, **k)

    monkeypatch.setattr(CC.subprocess, "run", guard)
    return calls


def _kill(p):
    try:
        p.kill()
    except OSError:
        pass
    p.wait(timeout=5)


def test_direct_child_found_without_fork(no_fork):
    p = _spawn("exec -a /opt/bin/codex sleep 30")
    try:
        assert _wait_for(lambda: _comm(p.pid).endswith("codex"))
        assert CC._codex_pid_under(os.getpid()) == p.pid
        assert no_fork == []
    finally:
        _kill(p)


def test_grandchild_under_bash_wrapper_found_without_fork(no_fork):
    p = _spawn("exec -a codex sleep 30 & wait")
    try:
        kid = _wait_for(lambda: [c for c in CC._child_pids(p.pid) if _comm(c) == "codex"])
        assert kid, "fixture: codex grandchild never appeared"
        no_fork.clear()
        assert CC._codex_pid_under(os.getpid()) == kid[0]
        assert no_fork == []
    finally:
        for c in CC._child_pids(p.pid):
            try:
                os.kill(c, 9)
            except OSError:
                pass
        _kill(p)


def test_two_codex_children_fail_closed(no_fork):
    a = _spawn("exec -a codex sleep 30")
    b = _spawn("exec -a codex sleep 30")
    try:
        assert _wait_for(lambda: _comm(a.pid) == "codex" and _comm(b.pid) == "codex")
        assert CC._codex_pid_under(os.getpid()) is None
        assert no_fork == []
    finally:
        _kill(a)
        _kill(b)


def test_child_pids_of_gone_pid_is_empty(no_fork):
    p = subprocess.Popen(["true"])
    p.wait(timeout=5)
    assert CC._child_pids(p.pid) == []
    assert no_fork == []
