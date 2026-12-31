"""headless_follow — the switch follows a blue-green swap (switch-follows-swap B).

A seat switched headless runs its conversation under its supervisor (scripts/seat_supervisor.py). A blue-green swap
promotes a green that is a TUI, and the old supervisor keeps driving the retired blue's sid. When a swap's identity is
committed and its effects are done (bg_arm on "complete" / "fallback-retained", bg_complete when it drains an
effects-incomplete or swap-timeout swap), ``launch`` starts this file DETACHED for a root switched headless or one an
earlier swap left a pending_fresh_green marker for (its own session, <data dir>/logs/headless-follow.log) and returns at
once: the beat never waits on a supervisor. One follow per root at a time: a follow queues on a flock in the seat's
headless dir, then checks again (a queued follow whose green is no longer canonical exits quietly; the newer one does
the work). The detached run keeps a strict order:

  1. the marker is written, then the switch goes off (only a person's `switch off` clears the marker) and the old
     supervisor is stopped, no --tui (the retired sid is not brought back);
  2. it is CONFIRMED gone by positive evidence: the supervisor's own lock (state/headless/<seat>/lock) can be taken and
     the pid it reported before the stop is dead. A status that only timed out is never "gone". Not gone within
     STOP_CONFIRM_S: no adopt (two supervisors on one seat must never happen);
  3. the green's context known and under READOPT_FLOOR: headless_adopt runs, keyed to the green generation id (it aborts,
     typing nothing, when canonical moved again), and the follow WAITS for it: the marker is cleared only on its rc 0,
     and only when it is still this green's (a newer follow may have written its own). The adopt is never killed.
     Otherwise (over the floor, or not known): the root stays TUI, the marker is written and gm gets one line. The
     next swap of that root whose green is under the floor adopts.

Every failure (stop, still-alive, adopt rc, an exception, a follow that waited too long for the lock) writes the marker so a later fresh green
retries, and mails gm once per (seat, green generation, step): the dedupe file is written only after the mail went.

    python3 scripts/lineage_daemon/wal/headless_follow.py <root> --orch-dir D [--green-generation N] \
        [--green-generation-id ID] [--green-sid S]
"""
import argparse
import fcntl
import glob
import json
import os
import sqlite3
import subprocess
import sys
import time

# scripts/lineage_daemon/wal/headless_follow.py -> scripts/ is two parents up; msg_store.py is in the checkout root.
_SCRIPTS = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_REPO = os.path.dirname(_SCRIPTS)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
import headless_switch as HS  # noqa: E402

# A green under this many context tokens is adopted. The heavy hydrate makes some greens ~250K at birth; adopting one
# of those would hand the headless runway guard (330K) a seat with almost no room.
READOPT_FLOOR = 150_000
MARKER = HS.PENDING_FRESH_GREEN
BY = "swap-readopt"
# How long the old supervisor has after `stop` to give up its lock and exit before the adopt is given up.
STOP_CONFIRM_S = 30.0
# headless_adopt's own idle wait, and the margin the follow waits past it: after the idle point adopt still exits the
# TUI (<= 20 s), types the takeover and waits for the supervisor (<= 30 x 6 s), about 215 s at worst. A follow that
# waits that long and more never cuts an adopt between its /exit and its takeover.
ADOPT_TIMEOUT_S = 3000
ADOPT_WAIT_MARGIN_S = 600
# How long a queued follow waits for the one holding the root's follow lock (its whole adopt wait, and more).
FOLLOW_LOCK_WAIT_S = ADOPT_TIMEOUT_S + ADOPT_WAIT_MARGIN_S + STOP_CONFIRM_S + 120
_sleep, _monotonic = time.sleep, time.monotonic


def marker_path(root, orch_dir):
    return HS.seat_dir(root, orch_dir) / MARKER


def read_marker(root, orch_dir):
    """The pending_fresh_green marker as a dict, or None (absent / unreadable)."""
    try:
        doc = json.loads(marker_path(root, orch_dir).read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _write_marker(root, orch_dir, generation_id):
    p = marker_path(root, orch_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"generation_id": generation_id,
                               "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")
    os.replace(tmp, p)


def _clear_marker(root, orch_dir):
    try:
        marker_path(root, orch_dir).unlink()
    except FileNotFoundError:
        pass


def green_generation_id(orch_dir, root, generation):
    """generations.id of the root's generation number `generation`, read only; None when unknown. The swap outcome's
    green_generation_id is 0 on the real seams, so the promoted row is looked up by its number."""
    if generation is None:
        return None
    db = os.path.join(str(orch_dir), "state", "orchestra-registry.db")
    if not os.path.exists(db):
        return None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            r = conn.execute("SELECT id FROM generations WHERE root = ? AND generation = ?",
                             (root, int(generation))).fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, ValueError, TypeError):
        return None
    return r[0] if r else None


def tokens(sid):
    """The context a Claude session holds: its newest transcript's last non-sidechain assistant usage (input +
    cache_read + cache_creation), the headless runway guard's measure. None when there is no transcript or usage."""
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    paths = glob.glob(os.path.join(base, "projects", "*", f"{sid}.jsonl"))
    if not paths:
        return None
    p = max(paths, key=os.path.getmtime)
    last = None
    with open(p, "rb") as f:
        f.seek(max(0, os.path.getsize(p) - 3_000_000))
        for raw in f:
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            u = (d.get("message") or {}).get("usage") if isinstance(d, dict) and d.get("type") == "assistant" else None
            if u and not d.get("isSidechain"):
                last = u
    if not last:
        return None
    return sum(int(last.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                "cache_creation_input_tokens"))


def _sup(orch_dir, *args):
    """The supervisor CLI, as the headless runway guard calls it (its own process, bounded)."""
    env = {**os.environ, "ORCHESTRA_DIR": str(orch_dir), "ORCH_DIR": str(orch_dir)}
    return subprocess.run([sys.executable, os.path.join(_SCRIPTS, "seat_supervisor.py"), *args],
                          capture_output=True, text=True, timeout=30, env=env)


def adopt_argv(root, generation_id):
    return [sys.executable, os.path.join(_SCRIPTS, "headless_adopt.py"), root,
            "--generation", str(generation_id), "--by", BY, "--timeout", str(ADOPT_TIMEOUT_S)]


def _run_adopt(root, generation_id, orch_dir, lock_fd=None):
    """headless_adopt in its own session, waited for (this run is already detached from the beat): its exit code,
    or "timeout" past its own idle wait plus the margin. A timed-out adopt is left running, never killed: a kill
    between its /exit and its takeover would leave the switch on with no TUI and no supervisor. `lock_fd`: the root's
    follow lock, inherited by the adopt, so no other follow runs while it lives (even after this one gave up on it)."""
    logs = os.path.join(str(orch_dir), "logs")
    os.makedirs(logs, exist_ok=True)
    env = {**os.environ, "ORCHESTRA_DIR": str(orch_dir), "ORCH_DIR": str(orch_dir)}
    with open(os.path.join(logs, "headless-follow.log"), "a") as out:
        p = subprocess.Popen(adopt_argv(root, generation_id), stdin=subprocess.DEVNULL, stdout=out,
                             stderr=subprocess.STDOUT, env=env, start_new_session=True,
                             pass_fds=(lock_fd,) if lock_fd is not None else ())
    try:
        return p.wait(timeout=ADOPT_TIMEOUT_S + ADOPT_WAIT_MARGIN_S)
    except subprocess.TimeoutExpired:
        return "timeout"


def _mail_gm(orch_dir, subject, body):
    """One gm notice, the way the fleet beat's alarm sends one (msg_store, imported from the checkout as bus_beat does).
    True only when the send went through."""
    try:
        if _REPO not in sys.path:
            sys.path.insert(0, _REPO)
        from msg_store import MessageStore
        MessageStore().send(from_agent="fleet-beat-bg", to_agent="gm", type="bg_notice", priority="medium",
                            subject=subject, body=body, source="fleet-beat")
        return True
    except Exception:  # noqa: BLE001 -- a notice is best effort; never wedge the follow
        return False


def wanted(root, orch_dir):
    """A follow has work for this root: switched headless, or a pending_fresh_green marker. File reads only."""
    entry = HS.load_switch(orch_dir=orch_dir).get(root)
    return (isinstance(entry, dict) and entry.get("headless") is True) or read_marker(root, orch_dir) is not None


def follow_argv(root, green, green_generation_id, orch_dir):
    argv = [sys.executable, os.path.abspath(__file__), root, "--orch-dir", str(orch_dir)]
    if (green or {}).get("generation") is not None:
        argv += ["--green-generation", str(green["generation"])]
    if green_generation_id is not None:
        argv += ["--green-generation-id", str(green_generation_id)]
    if (green or {}).get("session_id"):
        argv += ["--green-sid", str(green["session_id"])]
    return argv


def launch(root, green, green_generation_id, orch_dir):
    """bg_arm's post-commit effect: start the follow detached and return at once. "skip" when it has nothing to do,
    else "launched"."""
    if not wanted(root, orch_dir):
        return "skip"
    logs = os.path.join(str(orch_dir), "logs")
    os.makedirs(logs, exist_ok=True)
    env = {**os.environ, "ORCHESTRA_DIR": str(orch_dir), "ORCH_DIR": str(orch_dir)}
    with open(os.path.join(logs, "headless-follow.log"), "a") as out:
        subprocess.Popen(follow_argv(root, green, green_generation_id, orch_dir), stdin=subprocess.DEVNULL,
                         stdout=out, stderr=subprocess.STDOUT, env=env, start_new_session=True, close_fds=True)
    return "launched"


def _fail_once(root, orch_dir, key, step, detail, log):
    """One gm mail per (seat, green generation, step). The dedupe file is written only after the mail went, so a
    failed send is tried again by the next follow."""
    log(f"failed at {step}: {detail}")
    d = HS.seat_dir(root, orch_dir)
    done = d / f"follow-failed-{key}-{step}"
    if done.exists():
        return
    if not _mail_gm(orch_dir, f"[BG] {root}: headless follow failed at {step}",
                    f"{root}: after the swap to generation {key}, the headless follow failed at {step}: {detail}. "
                    f"It stays a TUI; the next swap whose green is fresh tries again."):
        return
    d.mkdir(parents=True, exist_ok=True)
    done.write_text(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + f" {detail}\n")


def _pid_alive(pid):
    try:
        with open(f"/proc/{int(pid)}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
    except (OSError, IndexError, ValueError):
        return False


def _lock_free(root, orch_dir):
    """The supervisor's own lock (seat_supervisor.Supervisor.main holds state/headless/<seat>/lock for its whole run)
    can be taken: no supervisor runs for the seat. Taken and released at once, so a new supervisor is never kept out."""
    d = HS.seat_dir(root, orch_dir)
    if not d.is_dir():
        return True
    with open(d / "lock", "a+") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        fcntl.flock(fh, fcntl.LOCK_UN)
    return True


def _gone(root, orch_dir, pid):
    """Positive evidence that the old supervisor is gone: its lock is free AND the pid it reported is dead."""
    return _lock_free(root, orch_dir) and (pid is None or not _pid_alive(pid))


def _stop_confirmed(root, orch_dir, key, log):
    """Stop the old supervisor and wait for positive evidence it is gone. A status that times out is not evidence:
    the stop is sent whenever the lock is held. False (gm told once) when it is not gone by STOP_CONFIRM_S."""
    pid = None
    try:
        pid = HS.status(root, orch_dir=orch_dir).get("supervisor_pid")
    except HS.SupervisorDown:
        pass
    if _gone(root, orch_dir, pid):
        return True
    r = _sup(orch_dir, "stop", root)
    log(f"old supervisor stop rc={r.returncode} pid={pid}")
    if r.returncode != 0:
        _fail_once(root, orch_dir, key, "stop", f"seat_supervisor.py stop exited {r.returncode}", log)
    deadline = _monotonic() + STOP_CONFIRM_S
    while not _gone(root, orch_dir, pid):
        if _monotonic() >= deadline:
            _fail_once(root, orch_dir, key, "still-alive",
                       f"its supervisor (pid {pid}) still holds its lock {STOP_CONFIRM_S:.0f} s after stop", log)
            return False
        _sleep(1.0)
    return True


def follow(root, green, green_generation_id, orch_dir, log=None):
    """The detached follow for one committed swap. Returns what it did: "skip" (not headless, no marker), "superseded"
    (its green is no longer canonical: a newer follow does the work), "adopt" (adopted: headless_adopt exited 0),
    "held" (the root stays TUI, marker written, gm told), "busy" (another follow held the root's lock past
    FOLLOW_LOCK_WAIT_S) or "failed" (a step failed: marker written, gm told once)."""
    log = log or (lambda msg: print(f"[headless-follow] {root}: {msg}", file=sys.stderr, flush=True))
    if not wanted(root, orch_dir):
        return "skip"
    sid = (green or {}).get("session_id")
    key = green_generation_id if green_generation_id is not None else (sid or f"t{int(time.time())}")
    d = HS.seat_dir(root, orch_dir)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "follow.lock", "a+") as lock:
        if not _lock_wait(lock, log):
            if _superseded(root, green_generation_id, orch_dir, log):
                return "superseded"
            log(f"another follow for this root held its lock past {FOLLOW_LOCK_WAIT_S} s: this one exits")
            _write_marker(root, orch_dir, green_generation_id)
            _fail_once(root, orch_dir, key, "busy", "another follow for the seat was still running", log)
            return "busy"
        # Queued behind another follow: the seat may have moved on meanwhile. Only the newest green is followed.
        if not wanted(root, orch_dir):
            return "skip"
        if _superseded(root, green_generation_id, orch_dir, log):
            return "superseded"
        touched = [read_marker(root, orch_dir) is not None]
        try:
            return _follow_locked(root, green, green_generation_id, orch_dir, key, touched, log, lock.fileno())
        except Exception as e:  # noqa: BLE001 -- never a silent death after the switch went off
            if touched[0]:
                try:
                    _write_marker(root, orch_dir, green_generation_id)
                except OSError:
                    pass
            _fail_once(root, orch_dir, key, "exception", f"{type(e).__name__}: {e}", log)
            return "failed"


def _superseded(root, green_generation_id, orch_dir, log):
    """This follow's green is no longer the seat's canonical generation: a newer follow has the seat. It exits quietly
    (no marker, no mail). Unknown (no generation id, or no store row) is not superseded."""
    if green_generation_id is None:
        return False
    now_gen = HS.canonical_generation_id(root, orch_dir)
    if now_gen is not None and now_gen != green_generation_id:
        log(f"generation {green_generation_id} is no longer canonical ({now_gen}): the newer follow has it")
        return True
    return False


def _lock_wait(lock, log):
    """Take the root's follow lock, queueing behind a running follow for up to FOLLOW_LOCK_WAIT_S."""
    deadline = _monotonic() + FOLLOW_LOCK_WAIT_S
    waited = False
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if _monotonic() >= deadline:
                return False
            if not waited:
                log("another follow for this root is running: queued")
                waited = True
            _sleep(5.0)


def _follow_locked(root, green, green_generation_id, orch_dir, key, touched, log, lock_fd=None):
    entry = HS.load_switch(orch_dir=orch_dir).get(root)
    headless = isinstance(entry, dict) and entry.get("headless") is True
    if not headless and read_marker(root, orch_dir) is None:
        return "skip"
    # 1-2. The old supervisor drove the retired blue's sid: THIS green's marker first, headless or held (a kill from here
    # on still leaves the seat to the next fresh green, and the adopt's rc 0 clears its own), then the switch off
    # (nothing brings it back as a supervisor; set directly, so the marker is kept), then the stop, confirmed gone
    # before anything adopts the seat.
    _write_marker(root, orch_dir, green_generation_id)
    touched[0] = True
    if headless:
        HS.set_switch(root, False, runtime="claude", by=BY, orch_dir=orch_dir)
    if not _stop_confirmed(root, orch_dir, key, log):
        _write_marker(root, orch_dir, green_generation_id)
        return "failed"
    sid = (green or {}).get("session_id")
    if not sid and green_generation_id is not None and \
            HS.canonical_generation_id(root, orch_dir) == green_generation_id:
        sid = HS.canonical_sid(root, orch_dir)
    n = tokens(sid) if sid else None
    # 3. A fresh green: adopt it (headless_adopt switches it on after its own checks). The marker goes only on rc 0.
    if n is not None and n < READOPT_FLOOR and green_generation_id is not None:
        log(f"adopting generation={green_generation_id} sid={str(sid)[:8]} tokens={n}")
        try:
            rc = _run_adopt(root, green_generation_id, orch_dir, lock_fd=lock_fd)
        except (OSError, subprocess.SubprocessError) as e:
            rc = f"{type(e).__name__}: {e}"
        if rc == 0:
            mine = (read_marker(root, orch_dir) or {}).get("generation_id")
            if mine is None or mine == green_generation_id:    # a newer follow's marker is its own to clear
                _clear_marker(root, orch_dir)
            log(f"adopted generation={green_generation_id}")
            return "adopt"
        _write_marker(root, orch_dir, green_generation_id)
        _fail_once(root, orch_dir, key, "adopt", f"headless_adopt exited {rc}", log)
        return "failed"
    # Too full, or not known: stay TUI until a fresh green.
    _write_marker(root, orch_dir, green_generation_id)
    why = f"its green holds {n} tokens (floor {READOPT_FLOOR})" if n is not None else \
        "its green's context is not known"
    log(f"held as TUI: {why}")
    _mail_gm(orch_dir, f"[BG] {root}: headless held as TUI after the swap",
             f"{root} was headless; after the swap to generation {green_generation_id} it stays a TUI: {why}. "
             f"The next swap whose green is under the floor re-adopts it.")
    return "held"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="headless_follow.py")
    ap.add_argument("root")
    ap.add_argument("--orch-dir", required=True)
    ap.add_argument("--green-generation", type=int)
    ap.add_argument("--green-generation-id", type=int)
    ap.add_argument("--green-sid")
    a = ap.parse_args(argv)
    act = follow(a.root, {"generation": a.green_generation, "session_id": a.green_sid}, a.green_generation_id,
                 a.orch_dir)
    print(f"[headless-follow] {a.root}: {act}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
