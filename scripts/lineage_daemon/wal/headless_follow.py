"""headless_follow — the switch follows a blue-green swap (switch-follows-swap B).

A seat switched headless runs its conversation under its supervisor (scripts/seat_supervisor.py). A blue-green swap
promotes a green that is a TUI, and the old supervisor keeps driving the retired blue's sid. After a committed swap
bg_arm calls ``launch``: for a root switched headless, or one an earlier swap left a pending_fresh_green marker for, it
starts this file DETACHED (its own session, <data dir>/logs/headless-follow.log) and returns at once; the beat never
waits on a supervisor. The detached run (``follow``) keeps a strict order:

  1. the switch goes off and the old supervisor is stopped (no --tui: the retired sid is not brought back);
  2. it is CONFIRMED gone (its socket stops answering) within STOP_CONFIRM_S. Two supervisors on one seat must never
     happen: one still answering means no adopt (the marker is written, so a later fresh green retries);
  3. the green's context known and under READOPT_FLOOR: headless_adopt runs detached, keyed to the green generation id
     (it aborts, typing nothing, when canonical moved again before it types); the marker is cleared;
     otherwise (over the floor, or not known): the root stays TUI, the marker {generation_id, since} is written and gm
     gets one line. The next swap of that root whose green is under the floor adopts and clears it.

A failed step (the stop, a supervisor still answering, the adopt launch) mails gm once per (seat, green generation,
step), deduped by a marker in the seat's headless dir.

    python3 scripts/lineage_daemon/wal/headless_follow.py <root> --orch-dir D --green-generation N \
        [--green-generation-id ID] [--green-sid S]
"""
import argparse
import glob
import json
import os
import sqlite3
import subprocess
import sys
import time

# scripts/lineage_daemon/wal/headless_follow.py -> scripts/ is two parents up.
_SCRIPTS = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
import headless_switch as HS  # noqa: E402

# A green under this many context tokens is adopted. The heavy hydrate makes some greens ~250K at birth; adopting one
# of those would hand the headless runway guard (330K) a seat with almost no room.
READOPT_FLOOR = 150_000
MARKER = "pending_fresh_green"
BY = "swap-readopt"
# How long the old supervisor has to stop answering after `stop` before the adopt is given up.
STOP_CONFIRM_S = 30.0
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
            "--generation", str(generation_id), "--by", BY]


def _launch_adopt(root, generation_id, orch_dir):
    """headless_adopt, detached (its own session and log): it waits for the green's TUI to go idle, which the beat
    must never wait for."""
    logs = os.path.join(str(orch_dir), "logs")
    os.makedirs(logs, exist_ok=True)
    env = {**os.environ, "ORCHESTRA_DIR": str(orch_dir), "ORCH_DIR": str(orch_dir)}
    with open(os.path.join(logs, f"headless-follow-{root}.log"), "a") as out:
        subprocess.Popen(adopt_argv(root, generation_id), stdin=subprocess.DEVNULL, stdout=out,
                         stderr=subprocess.STDOUT, env=env, start_new_session=True, close_fds=True)


def _mail_gm(orch_dir, subject, body):
    """One gm notice, the way the fleet beat's alarm sends one (msg_store). Best effort."""
    try:
        if str(orch_dir) not in sys.path:
            sys.path.insert(0, str(orch_dir))
        from msg_store import MessageStore
        MessageStore().send(from_agent="fleet-beat-bg", to_agent="gm", type="bg_notice", priority="medium",
                            subject=subject, body=body, source="fleet-beat")
    except Exception:  # noqa: BLE001 -- a notice is best effort; never wedge the beat
        pass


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


def _fail_once(root, orch_dir, generation_id, step, detail, log):
    """One gm mail per (seat, green generation, step); a marker file in the seat's headless dir dedupes it."""
    log(f"failed at {step}: {detail}")
    d = HS.seat_dir(root, orch_dir)
    d.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(d / f"follow-failed-{generation_id}-{step}"), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return
    with os.fdopen(fd, "w") as fh:
        fh.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + f" {detail}\n")
    _mail_gm(orch_dir, f"[BG] {root}: headless follow failed at {step}",
             f"{root}: after the swap to generation {generation_id}, the headless follow failed at {step}: {detail}. "
             f"It was not re-adopted; it stays a TUI.")


def _supervisor_up(root, orch_dir):
    try:
        HS.status(root, orch_dir=orch_dir)
        return True
    except HS.SupervisorDown:
        return False


def _stop_confirmed(root, orch_dir, generation_id, log):
    """Stop the old supervisor and wait until its socket stops answering. False (gm told once) when it is not gone
    by STOP_CONFIRM_S."""
    if not _supervisor_up(root, orch_dir):
        return True
    try:
        r = _sup(orch_dir, "stop", root)
        log(f"old supervisor stop rc={r.returncode}")
        if r.returncode != 0:
            _fail_once(root, orch_dir, generation_id, "stop", f"seat_supervisor.py stop exited {r.returncode}", log)
    except (OSError, subprocess.SubprocessError) as e:
        _fail_once(root, orch_dir, generation_id, "stop", f"{type(e).__name__}: {e}", log)
    deadline = _monotonic() + STOP_CONFIRM_S
    while _supervisor_up(root, orch_dir):
        if _monotonic() >= deadline:
            _fail_once(root, orch_dir, generation_id, "still-alive",
                       f"its supervisor still answers {STOP_CONFIRM_S:.0f} s after stop", log)
            return False
        _sleep(1.0)
    return True


def follow(root, green, green_generation_id, orch_dir, log=None):
    """The detached follow for one committed swap. Returns what it did: "skip" (not headless, no marker), "adopt"
    (adopt launched), "held" (the root stays TUI, marker written, gm told), or "failed" (a step failed, gm told once)."""
    log = log or (lambda msg: print(f"[headless-follow] {root}: {msg}", file=sys.stderr, flush=True))
    entry = HS.load_switch(orch_dir=orch_dir).get(root)
    headless = isinstance(entry, dict) and entry.get("headless") is True
    marker = read_marker(root, orch_dir)
    if not headless and marker is None:
        return "skip"
    # 1-2. The old supervisor drove the retired blue's sid: off first (nothing brings it back as a supervisor), then
    # stopped, and confirmed gone before anything adopts the seat.
    if headless:
        HS.set_switch(root, False, runtime="claude", by=BY, orch_dir=orch_dir)
    if not _stop_confirmed(root, orch_dir, green_generation_id, log):
        _write_marker(root, orch_dir, green_generation_id)
        return "failed"
    sid = (green or {}).get("session_id")
    if not sid and green_generation_id is not None and \
            HS.canonical_generation_id(root, orch_dir) == green_generation_id:
        sid = HS.canonical_sid(root, orch_dir)
    n = tokens(sid) if sid else None
    # 3. A fresh green: adopt it (headless_adopt switches it on after its own checks).
    if n is not None and n < READOPT_FLOOR and green_generation_id is not None:
        try:
            _launch_adopt(root, green_generation_id, orch_dir)
        except (OSError, subprocess.SubprocessError) as e:
            _fail_once(root, orch_dir, green_generation_id, "adopt-launch", f"{type(e).__name__}: {e}", log)
            _write_marker(root, orch_dir, green_generation_id)
            return "failed"
        _clear_marker(root, orch_dir)
        log(f"adopt launched generation={green_generation_id} sid={str(sid)[:8]} tokens={n}")
        return "adopt"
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
