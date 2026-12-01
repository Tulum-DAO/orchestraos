"""One process snapshot per cycle (gm msg_4ff9f7ac, B3, 12-01): agent-status reads every pane's tty, pane id
and process rows from ONE `ps -e` + ONE `tmux list-panes -a`, cached for a few seconds, instead of a
`tmux display-message` x2 and a `ps -t` per pane. Measured before: ~116 ps/min from agent-status alone.
Fake fleet, fake subprocess: counts the forks and checks the answers are the same either way."""
import importlib.util
import os
import subprocess
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
N = 10


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / "agent-status.py")
    A = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(A)
    return A


class Fleet:
    """N seats s0..s9, each a claude on pts/<i> with one child; s3 has no agent CLI on its tty."""

    def __init__(self):
        self.calls = []

    def ps_rows(self):
        out = []
        for i in range(N):
            if i == 3:
                out.append(f"{1000 + i} 1 pts/{i} 0.0 4000 01:00 -bash")
                continue
            out.append(f"{1000 + i} 1 pts/{i} 3.5 512000 10:00 /home/u/.local/bin/claude --resume x")
            out.append(f"{2000 + i} {1000 + i} pts/{i} 0.0 1000 00:05 /bin/bash -c sleep 5")
        return out

    def __call__(self, args, **kw):
        if args[:3] == ["nice", "-n", "19"]:
            args = args[3:]
        self.calls.append(tuple(args))
        ok = lambda s: types.SimpleNamespace(returncode=0, stdout=s, stderr="")   # noqa: E731
        if args[:2] == ["ps", "-e"]:
            return ok("\n".join(r for r in self.ps_rows()) + "\n")
        if args[:2] == ["tmux", "list-panes"]:
            return ok("\n".join(f"s{i}\t1\t1\t/dev/pts/{i}\t%{i}" for i in range(N)) + "\n")
        if args[:2] == ["tmux", "display-message"]:
            if not args[3][1:].isdigit():
                return types.SimpleNamespace(returncode=1, stdout="", stderr="no such session")
            i = int(args[3][1:])
            return ok(f"/dev/pts/{i}\n" if "pane_tty" in args[-1] else f"%{i}\n")
        if args[:2] == ["ps", "-ww"]:
            t = args[3]
            return ok("\n".join(" ".join(r.split()[:2] + r.split()[3:]) for r in self.ps_rows()
                                if r.split()[2] == t) + "\n")
        return ok("")


def _forks(calls):
    return [c for c in calls if c[0] in ("ps", "tmux")]


def _cycle(A):
    return [(A.get_pane_tty(f"s{i}"), A.get_pane_id(f"s{i}"), A.check_claude_process(f"s{i}")) for i in range(N)]


def _rig(monkeypatch, tmp_path, ttl):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    monkeypatch.setenv("PROC_SNAPSHOT_TTL_S", str(ttl))
    fleet = Fleet()
    monkeypatch.setattr(subprocess, "run", fleet)
    A = _load(f"agent_status_snap_{ttl}")
    monkeypatch.setattr(A, "_headless_seat", lambda s: None)
    return A, fleet


def test_one_cycle_over_the_fleet_forks_twice_not_per_pane(monkeypatch, tmp_path):
    A, fleet = _rig(monkeypatch, tmp_path, 5)
    _cycle(A)
    forks = _forks(fleet.calls)
    assert len(forks) == 2, forks                         # one ps -e, one tmux list-panes
    assert not [c for c in forks if c[:2] in (("tmux", "display-message"), ("ps", "-ww"))]
    _cycle(A)                                             # a second reader within the TTL: no fork at all
    assert len(_forks(fleet.calls)) == 2
    assert oct(os.stat(tmp_path / "state" / "proc-snapshot.json").st_mode & 0o777) == "0o600"


def test_the_answers_are_the_same_as_the_per_pane_reads(monkeypatch, tmp_path):
    A, fleet = _rig(monkeypatch, tmp_path, 5)
    with_snapshot = _cycle(A)
    B, fleet2 = _rig(monkeypatch, tmp_path / "off", 5)
    monkeypatch.setattr(B, "_snap", lambda: (None, None))  # the old path: per-pane display-message + ps -t
    per_pane = _cycle(B)
    assert with_snapshot == per_pane
    assert len(_forks(fleet2.calls)) == 4 * N             # before: 40 forks for 10 seats (tty read twice + id + ps -t)
    assert with_snapshot[3][2]["running"] is False and with_snapshot[0][2]["children"] == 1


def test_a_session_missing_from_the_snapshot_falls_back_to_its_own_read(monkeypatch, tmp_path):
    A, fleet = _rig(monkeypatch, tmp_path, 5)
    _cycle(A)
    assert A.get_pane_tty("s99-new") is None              # unknown to the snapshot: the per-pane read runs
    assert ("tmux", "display-message", "-t", "s99-new", "-p", "#{pane_tty}") in fleet.calls


def test_ttl_is_capped_at_60_and_0_reads_fresh(monkeypatch, tmp_path):
    import importlib.util as u
    spec = u.spec_from_file_location("ps_snap_t", HERE / "proc_snapshot.py")
    P = u.module_from_spec(spec)
    spec.loader.exec_module(P)
    monkeypatch.setenv("PROC_SNAPSHOT_TTL_S", "600")
    assert P.ttl_s() == 60.0
    monkeypatch.setenv("PROC_SNAPSHOT_TTL_S", "0")
    A, fleet = _rig(monkeypatch, tmp_path, 0)
    A.check_claude_process("s0")
    A.check_claude_process("s1")
    assert len([c for c in fleet.calls if c[:2] == ("ps", "-e")]) >= 2   # no cache: fresh every call
