"""One process + pane snapshot per cycle, shared by every reader.

agent-status read each pane with its own `tmux display-message` (tty, pane id) and its own `ps -t <tty>`,
so one `agent-status --all` over ~70 seats forked a few hundred times, and the per-tool-call hooks, the
menu bridge and the approval notifier repeated that minute after minute (measured 12-01: ~116 ps/min from
agent-status alone). Here ONE `ps -e` and ONE `tmux list-panes -a` serve every pane, cached in
<data dir>/state/proc-snapshot.json for TTL seconds.

- TTL: PROC_SNAPSHOT_TTL_S, default 5 s, never above 60 (a busy/idle read from a stale process tree is
  wrong for at most TTL seconds). 0 turns the cache off: every call reads fresh, as before.
- One writer: whoever finds the file stale takes the lock without waiting and refreshes, at nice 19.
  A reader that loses the race reads the existing file (up to MAX_STALE_S old) and never forks.
- Fail-safe: any error returns None and the caller keeps its old per-pane path.
The file holds process command lines, so it is written 0600.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time

DEFAULT_TTL_S = 5.0
MAX_TTL_S = 60.0
MAX_STALE_S = 60.0
_PANE_FMT = "#{session_name}\t#{window_active}\t#{pane_active}\t#{pane_tty}\t#{pane_id}"


def _data_dir():
    d = os.environ.get("ORCHESTRA_DIR")
    if d:
        return d
    try:
        from orchestra_cli.settings import data_dir
        return str(data_dir())
    except Exception:  # noqa: BLE001
        return os.path.expanduser("~/.orchestra")


def ttl_s():
    try:
        v = float(os.environ.get("PROC_SNAPSHOT_TTL_S", DEFAULT_TTL_S))
    except ValueError:
        v = DEFAULT_TTL_S
    return max(0.0, min(v, MAX_TTL_S))


def path():
    return os.path.join(_data_dir(), "state", "proc-snapshot.json")


def take(runner=subprocess.run, now=None):
    """Read the process table and the pane map once. None if either read fails."""
    # `nice` execs the command in the same child (no extra fork); never preexec_fn: it can deadlock in a
    # threaded caller (the gateway imports this module).
    ps = runner(["nice", "-n", "19", "ps", "-e", "-ww", "-o", "pid=,ppid=,tty=,pcpu=,rss=,etime=,args="],
                capture_output=True, text=True, timeout=10)
    if ps.returncode != 0:
        return None
    rows = []
    for line in ps.stdout.splitlines():
        parts = line.split(None, 6)
        if len(parts) >= 7:
            rows.append(parts)
    tm = runner(["nice", "-n", "19", "tmux", "list-panes", "-a", "-F", _PANE_FMT],
                capture_output=True, text=True, timeout=10)
    panes = {}
    if tm.returncode == 0:
        for line in tm.stdout.splitlines():
            f = line.split("\t")
            if len(f) != 5:
                continue
            sess, win_active, pane_active, tty, pane_id = f
            cur = panes.get(sess)
            active = win_active == "1" and pane_active == "1"
            if cur is None or (active and not cur["active"]):
                panes[sess] = {"tty": tty, "pane_id": pane_id, "active": active}
    return {"ts": time.time() if now is None else now, "ps": rows, "panes": panes}


def _read(p):
    try:
        with open(p) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _write(p, snap):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = f"{p}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(snap, fh)
    os.replace(tmp, p)


def get(runner=subprocess.run, clock=time.time):
    """The shared snapshot, fresh within TTL; None when it cannot be had (caller falls back)."""
    try:
        ttl = ttl_s()
        if ttl <= 0:
            return take(runner)
        p = path()
        snap = _read(p)
        now = clock()
        if snap and now - snap.get("ts", 0) <= ttl:
            return snap
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".lock", "a") as lk:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # another process is refreshing: use what is there if it is not too old, else wait for it
                if snap and now - snap.get("ts", 0) <= MAX_STALE_S:
                    return snap
                fcntl.flock(lk, fcntl.LOCK_EX)
                fresh = _read(p)
                return fresh if fresh and clock() - fresh.get("ts", 0) <= MAX_STALE_S else None
            fresh = _read(p)                       # someone may have refreshed while we checked
            if fresh and clock() - fresh.get("ts", 0) <= ttl:
                return fresh
            snap = take(runner, now=clock())
            if snap is not None:
                _write(p, snap)
            return snap
    except Exception:  # noqa: BLE001 — fail-safe: the caller keeps its own per-pane read
        return None


def pane(snap, session):
    """{tty, pane_id} for a session's active pane, or None."""
    return ((snap or {}).get("panes") or {}).get(session)


def rows_on_tty(snap, tty):
    """ps rows on one tty, in the shape check_claude_process parses: [pid, ppid, pcpu, rss, etime, args]."""
    t = tty.replace("/dev/", "")
    return [[r[0], r[1], r[3], r[4], r[5], r[6]] for r in (snap or {}).get("ps", []) if r[2] == t]


def row_for_pid(snap, pid):
    pid = str(pid)
    return next((r for r in (snap or {}).get("ps", []) if r[0] == pid), None)


def children_of(snap, pid):
    pid = str(pid)
    return sum(1 for r in (snap or {}).get("ps", []) if r[1] == pid)
