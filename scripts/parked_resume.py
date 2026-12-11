"""parked_resume.py — wake a PARKED seat when mail arrives for it.

A memory ceiling may park an idle seat: it leaves $ORCHESTRA_DIR/state/parked/<root>.json (schema 1;
written BEFORE the kill, "state": "parking" then "parked") and closes the seat's tmux session. Mail to
that seat must not wait for an idle pane that no longer exists. At delivery time the router asks this
module whether the address belongs to a parked root, and if so starts ONE wake: a detached runner
(`python3 parked_resume.py run <root> <msg_id>`) that calls the resume helper and records the result
in $ORCHESTRA_DIR/state/parked-wakes/<root>.json. The router waits a short while for it (WAKE_WAIT_S)
and delivers the mail as the woken seat's first prompt; a wake that ends later is picked up by the
next pass, and a successful runner kicks one.

The router never touches tmux or spawns a seat itself: the helper owns that, and it is idempotent with
a per-seat lock (it waits out a park in flight). Helper contract:
    python3 <helper> resume <root> --why mail:<msg_id>
    rc 0 + one JSON line {"root","action":"resumed"|"not-parked"|"already-up","ms"} = the seat is up
    rc 2 = not parked AND no session (a dead seat: normal no-delivery handling)
    any other rc, a timeout or a missing helper = the wake failed: the row stays PENDING (never
    dead-lettered), gm is told once per failure episode, and the root is not retried for BACKOFF_S.

No parked file -> no call and no cost: one stat per undeliverable address per pass.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

RESUME_TIMEOUT_S = 150          # the helper's own spawn timeout is 120 s, plus a park in flight
WAKE_WAIT_S = 20.0              # a pass waits at most this long for its wakes (all roots together)
BACKOFF_S = 300.0               # a root whose wake failed is not tried again for this long
MAX_STARTS_PER_PASS = 4         # a broadcast to many parked seats wakes them a few at a time
_ALIAS_RE = re.compile(r"-g\d+$")


def _orch_dir() -> Path:
    env = os.environ.get("ORCHESTRA_DIR") or os.environ.get("ORCH_DIR")
    if env:
        return Path(env)
    try:   # the ONE data-dir default, as the router and msg_store resolve it
        sys.path.append(str(Path(__file__).resolve().parent.parent))
        from orchestra_cli.settings import data_dir
        return Path(data_dir())
    except Exception:  # noqa: BLE001
        return Path(os.path.expanduser("~/.orchestra"))


def parked_dir() -> Path:
    return _orch_dir() / "state" / "parked"


def _wake_dir() -> Path:
    return _orch_dir() / "state" / "parked-wakes"


def helper_path() -> Path:
    return Path(os.environ.get("ORCHESTRA_RESUME_HELPER")
                or _orch_dir() / "scripts" / "memory_ceiling.py")


def _alarm_file() -> Path:
    return _orch_dir() / "state" / "parked-resume-alarms.json"


def _safe_root(name) -> bool:
    return isinstance(name, str) and bool(name) and "/" not in name and "\0" not in name \
        and not name.startswith(".")


def parked_root_for(agent: str, meta: dict) -> str | None:
    """The parked root this address belongs to, or None. Candidates, in order: the address
    itself, its lineage_root, and the address with a -gN alias suffix removed. A parked file
    exists for at most one of them (one file per canonical root)."""
    entry = (meta or {}).get(agent) or {}
    cands = [agent, entry.get("lineage_root"), _ALIAS_RE.sub("", agent or "")]
    seen = set()
    for c in cands:
        if not _safe_root(c) or c in seen:
            continue
        seen.add(c)
        if (parked_dir() / f"{c}.json").is_file():
            return c
    return None


def root_candidates(agent: str, session: str | None, meta: dict) -> set:
    """Every name the parked root of `agent` / `session` can go by (the address, its lineage_root,
    the session, and each without a -gN alias suffix)."""
    entry = (meta or {}).get(agent) or {}
    names = {agent, entry.get("lineage_root"), session}
    return {n for x in names if x for n in (x, _ALIAS_RE.sub("", x)) if _safe_root(n)}


def parked_session(root: str) -> str | None:
    """tmux_session named by the parked file (it may already be gone: resume deletes it)."""
    try:
        doc = json.loads((parked_dir() / f"{root}.json").read_text())
        return doc.get("tmux_session") or root
    except Exception:  # noqa: BLE001 — unreadable/absent file = no answer
        return None


# --- the helper call (runs inside the detached runner) ----------------------------------------

def resume(root: str, msg_id: str, *, run=subprocess.run, timeout_s: float = RESUME_TIMEOUT_S):
    """One helper call. Returns (ok, info); info carries rc. ok is True only on rc 0. Never raises."""
    helper = helper_path()
    t0 = time.time()
    if not helper.is_file():
        return False, {"root": root, "action": "failed", "rc": None, "error": f"helper missing: {helper}"}
    try:
        r = run([sys.executable, str(helper), "resume", root, "--why", f"mail:{msg_id}"],
                capture_output=True, text=True, timeout=timeout_s, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return False, {"root": root, "action": "failed", "rc": None,
                       "error": f"timeout after {timeout_s:.0f} s"}
    except Exception as e:  # noqa: BLE001 — a broken helper is a failed resume, never a crash
        return False, {"root": root, "action": "failed", "rc": None, "error": f"{type(e).__name__}: {e}"}
    info = {}
    for line in reversed((r.stdout or "").strip().splitlines()):
        try:
            info = json.loads(line)
            break
        except ValueError:
            continue
    if not isinstance(info, dict):
        info = {}
    info.setdefault("root", root)
    info["rc"] = r.returncode
    info["runner_ms"] = int((time.time() - t0) * 1000)
    if r.returncode != 0:
        info.setdefault("action", "failed")
        err = (r.stderr or "").strip().splitlines()
        if err:
            info["error"] = err[-1][:200]
        return False, info
    return True, info


# --- wake state: one file per root, written by the router (start) and the runner (result) -----

def _write_json(p: Path, d: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(d, indent=1))
    os.replace(tmp, p)


def _state_path(root: str) -> Path:
    return _wake_dir() / f"{root}.json"


def _read_state(root: str) -> dict | None:
    try:
        d = json.loads(_state_path(root).read_text())
        return d if isinstance(d, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _runner_alive(pid) -> bool:
    """The runner is still running: the pid exists AND is this script (a reused pid is not)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        try:
            os.kill(pid, 0)          # no /proc: existence only
            return True
        except OSError:
            return False
    return b"parked_resume.py" in cmd and b"\0run\0" in cmd


def wake_status(root: str):
    """(kind, state): 'none' (no wake on record), 'running', 'ok', 'dead' (rc 2) or 'failed'
    (a failed result, or a runner that died without one). state carries `finished` on a result."""
    st = _read_state(root)
    if st is None:
        return "none", None
    if not st.get("done"):
        if _runner_alive(st.get("pid")) or (st.get("pid") is None
                                             and time.time() - float(st.get("started_ts") or 0) < 30):
            return "running", st
        st = {**st, "done": True, "ok": False, "rc": None, "finished_ts": st.get("started_ts"),
              "info": {"root": root, "action": "failed", "error": "the wake runner ended without a result"}}
        return "failed", st
    if st.get("ok"):
        return "ok", st
    if st.get("rc") == 2:
        return "dead", st
    return "failed", st


def in_backoff(st: dict | None, now: float | None = None) -> bool:
    """A failed wake of THIS park is younger than BACKOFF_S. A park newer than the failure (the
    parked file rewritten since) is a new park: no backoff."""
    now = time.time() if now is None else now
    if not st:
        return False
    fin = float(st.get("finished_ts") or 0)
    try:
        if (parked_dir() / f"{st.get('root')}.json").stat().st_mtime > fin:
            return False
    except OSError:
        pass
    return now - fin < BACKOFF_S


def start_wake(root: str, msg_id: str, *, popen=subprocess.Popen) -> bool:
    """Start the detached runner for `root`. True when it started. Never raises."""
    try:
        now = time.time()
        _write_json(_state_path(root), {"root": root, "msg_id": msg_id, "started_ts": now, "pid": None,
                                        "done": False})
        env = {**os.environ, "ORCHESTRA_DIR": str(_orch_dir())}
        # The runner records its own pid: a write from here could land after its result and wipe it.
        popen([sys.executable, str(Path(__file__).resolve()), "run", root, msg_id], env=env,
              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
              start_new_session=True, close_fds=True)
        return True
    except Exception:  # noqa: BLE001
        return False


def wait_for(roots, timeout_s: float, *, sleep=time.sleep) -> None:
    """Return when none of `roots` is still running, or after timeout_s."""
    end = time.monotonic() + max(0.0, timeout_s)
    while True:
        if not any(wake_status(r)[0] == "running" for r in roots):
            return
        if time.monotonic() >= end:
            return
        sleep(0.2)


def forget(root: str) -> None:
    """The seat took mail: drop its wake record and end any alarm episode."""
    try:
        _state_path(root).unlink()
    except OSError:
        pass
    clear_alarm(root)


def marked_roots() -> set:
    """Roots with a wake record or an open alarm episode (read once per router pass)."""
    out = set()
    try:
        out |= {p.stem for p in _wake_dir().glob("*.json")}
    except OSError:
        pass
    out |= set(_load_alarms())
    return out


def run(root: str, msg_id: str) -> int:
    """The detached runner: one helper call, the result recorded, a router pass kicked on success."""
    st = _read_state(root) or {"root": root, "msg_id": msg_id, "started_ts": time.time()}
    _write_json(_state_path(root), {**st, "pid": os.getpid(), "done": False})
    ok, info = resume(root, msg_id)
    _write_json(_state_path(root), {**st, "pid": os.getpid(), "done": True, "ok": ok, "rc": info.get("rc"),
                                    "info": info, "finished_ts": time.time()})
    if ok:
        try:   # the router may have stopped waiting: deliver now rather than at the next beat
            sys.path.append(str(Path(__file__).resolve().parent.parent))
            import msg_store
            msg_store.kick_router_after_send(_orch_dir() / "state" / "tasks.db")
        except Exception:  # noqa: BLE001 — the beat delivers it anyway
            pass
    return 0


# --- alarm episodes ----------------------------------------------------------------------------

def _load_alarms() -> dict:
    try:
        d = json.loads(_alarm_file().read_text())
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def should_alarm(root: str) -> bool:
    """True once per failure episode of `root`: the first failure records it, later ones are quiet
    until the seat takes mail again (forget)."""
    d = _load_alarms()
    if root in d:
        return False
    d[root] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        _write_json(_alarm_file(), d)
    except Exception:  # noqa: BLE001 — alarm bookkeeping never breaks delivery
        pass
    return True


def alarm_open(root: str) -> bool:
    return root in _load_alarms()


def clear_alarm(root: str) -> None:
    d = _load_alarms()
    if d.pop(root, None) is not None:
        try:
            _write_json(_alarm_file(), d)
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "run" and _safe_root(sys.argv[2]):
        sys.exit(run(sys.argv[2], sys.argv[3]))
    print("usage: parked_resume.py run <root> <msg_id>", file=sys.stderr)
    sys.exit(64)
