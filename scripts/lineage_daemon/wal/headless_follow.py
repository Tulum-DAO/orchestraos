"""headless_follow — the switch follows a blue-green swap (switch-follows-swap B).

A seat switched headless runs its conversation under its supervisor (scripts/seat_supervisor.py). A blue-green swap
promotes a green that is a TUI, and the old supervisor keeps driving the retired blue's sid. bg_arm._do_swap calls
``follow`` as a post-commit effect, for a root switched headless or one an earlier swap left a pending_fresh_green
marker for:

  1. the old supervisor is stopped (no --tui: the retired sid is not brought back) and the switch goes off, so the
     green stays a TUI until it is adopted;
  2. the green's context known and under READOPT_FLOOR: headless_adopt runs detached, keyed to the green generation id
     (it aborts, typing nothing, when canonical moved again before it types); the marker is cleared;
  3. otherwise (over the floor, or not known): the root stays TUI, the marker {generation_id, since} is written and gm
     gets one line. The next swap of that root whose green is under the floor adopts and clears it.

Never raises into the caller's swap: bg_arm wraps it, and every external effect here is bounded.
"""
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


def follow(root, green, green_generation_id, orch_dir, log=None):
    """The post-commit effect for one committed swap. Returns what it did: "skip" (not headless, no marker),
    "adopt" (adopt launched) or "held" (the root stays TUI, marker written, gm told)."""
    log = log or (lambda msg: print(f"[headless-follow] {root}: {msg}", file=sys.stderr, flush=True))
    entry = HS.load_switch(orch_dir=orch_dir).get(root)
    headless = isinstance(entry, dict) and entry.get("headless") is True
    marker = read_marker(root, orch_dir)
    if not headless and marker is None:
        return "skip"
    # 1. The old supervisor drove the retired blue's sid: off first (nothing brings it back as a supervisor), then stop.
    if headless:
        HS.set_switch(root, False, runtime="claude", by=BY, orch_dir=orch_dir)
    try:
        HS.status(root, orch_dir=orch_dir)
        r = _sup(orch_dir, "stop", root)
        log(f"old supervisor stopped rc={r.returncode}")
    except HS.SupervisorDown:
        pass
    sid = (green or {}).get("session_id")
    if not sid and green_generation_id is not None and \
            HS.canonical_generation_id(root, orch_dir) == green_generation_id:
        sid = HS.canonical_sid(root, orch_dir)
    n = tokens(sid) if sid else None
    # 2. A fresh green: adopt it (headless_adopt switches it on after its own checks).
    if n is not None and n < READOPT_FLOOR and green_generation_id is not None:
        _launch_adopt(root, green_generation_id, orch_dir)
        _clear_marker(root, orch_dir)
        log(f"adopt launched generation={green_generation_id} sid={str(sid)[:8]} tokens={n}")
        return "adopt"
    # 3. Too full, or not known: stay TUI until a fresh green.
    _write_marker(root, orch_dir, green_generation_id)
    why = f"its green holds {n} tokens (floor {READOPT_FLOOR})" if n is not None else \
        "its green's context is not known"
    log(f"held as TUI: {why}")
    _mail_gm(orch_dir, f"[BG] {root}: headless held as TUI after the swap",
             f"{root} was headless; after the swap to generation {green_generation_id} it stays a TUI: {why}. "
             f"The next swap whose green is under the floor re-adopts it.")
    return "held"
