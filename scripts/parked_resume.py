"""parked_resume.py — wake a PARKED seat when mail arrives for it.

A memory ceiling may park an idle seat: its tmux session is closed and a parked file is left at
$ORCHESTRA_DIR/state/parked/<root>.json (schema 1). Mail to that seat must not wait for an idle
pane that no longer exists. At delivery time the router asks this module whether the address
belongs to a parked root; if so it makes ONE call to the resume helper, which reopens the session
from its saved conversation and deletes the parked file. The router then delivers the mail as the
woken seat's first prompt.

The router never touches tmux or spawns anything itself: the helper owns that, and it is
idempotent with a per-seat lock (two callers at once -> one resume). Helper contract:
    python3 <helper> resume <root> --why mail:<msg_id>
    exit 0 + one JSON line {"root","action":"resumed"|"not-parked"|"already-up","ms"} = the seat is up
    exit != 0 = resume failed: the row stays PENDING (never dead-lettered) and gm is told once.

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

RESUME_TIMEOUT_S = 150          # the helper's own spawn timeout is 120 s
_ALIAS_RE = re.compile(r"-g\d+$")


def _orch_dir() -> Path:
    return Path(os.environ.get("ORCHESTRA_DIR") or os.environ.get("ORCH_DIR")
                or os.path.expanduser("~/.orchestra"))


def parked_dir() -> Path:
    return _orch_dir() / "state" / "parked"


def helper_path() -> Path:
    return Path(os.environ.get("ORCHESTRA_RESUME_HELPER")
                or _orch_dir() / "scripts" / "memory_ceiling.py")


def _alarm_file() -> Path:
    return _orch_dir() / "state" / "parked-resume-alarms.json"


def _safe_root(name) -> bool:
    return bool(name) and "/" not in name and not name.startswith(".")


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


def parked_session(root: str) -> str | None:
    """tmux_session named by the parked file (it may already be gone: resume deletes it)."""
    try:
        doc = json.loads((parked_dir() / f"{root}.json").read_text())
        return doc.get("tmux_session") or root
    except Exception:  # noqa: BLE001 — unreadable/absent file = no answer
        return None


def resume(root: str, msg_id: str, *, run=subprocess.run, timeout_s: float = RESUME_TIMEOUT_S):
    """One helper call. Returns (ok, info). ok is True only on exit 0. Never raises."""
    helper = helper_path()
    t0 = time.time()
    if not helper.is_file():
        return False, {"root": root, "action": "failed", "error": f"helper missing: {helper}"}
    try:
        r = run([sys.executable, str(helper), "resume", root, "--why", f"mail:{msg_id}"],
                capture_output=True, text=True, timeout=timeout_s, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return False, {"root": root, "action": "failed", "error": f"timeout after {timeout_s:.0f} s"}
    except Exception as e:  # noqa: BLE001 — a broken helper is a failed resume, never a crash
        return False, {"root": root, "action": "failed", "error": f"{type(e).__name__}: {e}"}
    info = {}
    for line in reversed((r.stdout or "").strip().splitlines()):
        try:
            info = json.loads(line)
            break
        except ValueError:
            continue
    info.setdefault("root", root)
    info["router_ms"] = int((time.time() - t0) * 1000)
    if r.returncode != 0:
        info.setdefault("action", "failed")
        info["rc"] = r.returncode
        err = (r.stderr or "").strip().splitlines()
        if err:
            info["error"] = err[-1][:200]
        return False, info
    return True, info


def _load_alarms() -> dict:
    try:
        return json.loads(_alarm_file().read_text())
    except Exception:  # noqa: BLE001
        return {}


def _save_alarms(d: dict) -> None:
    p = _alarm_file()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1))
        os.replace(tmp, p)
    except Exception:  # noqa: BLE001 — alarm bookkeeping never breaks delivery
        pass


def should_alarm(root: str) -> bool:
    """True once per failure episode of `root`: the first failure records it, later ones are
    quiet until a resume succeeds (clear_alarm)."""
    d = _load_alarms()
    if root in d:
        return False
    d[root] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _save_alarms(d)
    return True


def clear_alarm(root: str) -> None:
    d = _load_alarms()
    if d.pop(root, None) is not None:
        _save_alarms(d)
