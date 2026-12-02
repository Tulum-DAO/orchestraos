"""B3 (gm msg_4ff9f7ac): the claude-pid walk reads a process's children from /proc, never `pgrep -P` per pid."""
import os
import subprocess
import sys
import time

sys.path.insert(0, "scripts")
from lineage_daemon.wal import ctx_adapters  # noqa: E402


def test_children_come_from_proc_without_a_fork(monkeypatch):
    kid = subprocess.Popen(["sleep", "5"])
    try:
        time.sleep(0.1)
        calls = []
        real = subprocess.run
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a) or real(*a, **k))
        assert kid.pid in ctx_adapters._child_pids(os.getpid())
        assert not calls                                   # no pgrep, no fork
    finally:
        kid.kill()
        kid.wait()


def test_a_gone_pid_has_no_children():
    assert ctx_adapters._child_pids(2 ** 22 + 12345) == []
