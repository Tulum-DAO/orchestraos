"""C-R1: process-bound codex context reader (SPEC_codex-parity-phase2 §C-R1).

Source of truth is the CODEX ROLLOUT JSONL held OPEN by the pane's own codex
process — never pane text, model branding, file mtime, or "most recent session"
(dossier §7: a resumable session id is not a process instance; the wrong-specimen
class). Token events are structured:

    {"type":"event_msg","payload":{"type":"token_count","info":{
        "last_token_usage": {..., "total_tokens": N},
        "model_context_window": M}}}

used_pct = last_token_usage.total_tokens / model_context_window (matches codex's
own footer math, verified against the live seat 2026-08-27).

FAIL-CLOSED contract (returns None => widget renders --/--):
  - no unique codex process on the pane's TTY / no pid resolvable
  - the process holds no open rollout JSONL
  - no token_count event with a valid window in the tail
Perf: reads only the last TAIL_BYTES of the rollout; callers may cache by
(pid, start-ticks, inode, offset) — the widget's 5s refresh must not rescan a
multi-MB transcript.
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess

TAIL_BYTES = 131072  # token_count events are frequent; 128KB tail is plenty
_ROLLOUT_SID_RE = re.compile(
    r"/\.codex/sessions/.+/rollout-.*-([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jsonl$")


def _pane_pid(session_name: str) -> int | None:
    """tmux pane pid for window 0 pane 0 of the session (fleet layout)."""
    try:
        r = subprocess.run(
            ["tmux", "display-message", "-p", "-t", f"={session_name}:0.0",
             "#{pane_pid}"],
            capture_output=True, text=True, timeout=5)
        return int(r.stdout.strip()) if r.returncode == 0 else None
    except (ValueError, subprocess.SubprocessError, OSError):
        return None


def _child_pids(pid: int) -> list[int]:
    """Direct children of `pid` from /proc/<pid>/task/*/children: no fork (B1: a `pgrep -P` per
    codex pane per status sweep was ~28 forks/min; same read as the beat's #779). Falls back to
    pgrep only when the kernel lacks the file for a pid that still exists."""
    files = glob.glob(f"/proc/{pid}/task/*/children")
    if files:
        out: list[int] = []
        for f in files:
            try:
                with open(f) as fh:
                    out += [int(x) for x in fh.read().split()]
            except (OSError, ValueError):
                continue
        # A child can move between task files while they are read (its thread exited); never count it twice,
        # or one codex reads as two and fails closed.
        return sorted(set(out))
    if not os.path.exists(f"/proc/{pid}"):
        return []
    try:
        r = subprocess.run(["pgrep", "-P", str(pid)],
                           capture_output=True, text=True, timeout=5)
        return [int(x) for x in r.stdout.split()] if r.returncode == 0 else []
    except (subprocess.SubprocessError, OSError, ValueError):
        return []


def _codex_pid_under(pane_pid: int) -> int | None:
    """The codex process under the pane shell. Checks the pane pid itself, then
    its children (/proc, _child_pids), matching the executable/cmdline — NEVER assumes the
    wrapper is the process (the wrapper-vs-child specimen class)."""
    def is_codex(pid: int) -> bool:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().decode(errors="replace")
            return "codex" in cmd.split("\x00")[0].rsplit("/", 1)[-1]
        except OSError:
            return False

    if is_codex(pane_pid):
        return pane_pid
    kids = _child_pids(pane_pid)
    hits = [k for k in kids if is_codex(k)]
    # descend one more level (bash -c wrapper case)
    if not hits:
        for k in kids:
            hits += [g for g in _child_pids(k) if is_codex(g)]
    return hits[0] if len(hits) == 1 else None   # ambiguity => fail closed


# Line 1 of a real rollout (session_meta, with the instructions payload) measured 18-23 KB on 145
# real rollouts; anything past this cap is not a rollout this reader can vouch for.
_META_CAP_BYTES = 1024 * 1024


def _rollout_kind(path: str) -> str | None:
    """'main' | 'subagent' from the rollout's line 1 (session_meta), else None.

    Codex 0.153 writes one rollout per spawned subagent next to the parent's and keeps it OPEN in
    the same process. A subagent's first user message is the PARENT's boot line, so neither the
    open FD nor "You are <seat>" can tell them apart; only session_meta does, three ways:
    thread_source == 'subagent', a source.subagent key, or parent_thread_id. 'main' needs
    thread_source == 'user' and none of those (codex review: shown, not inferred). None = line 1 could
    not be read as a session_meta (missing file, over the cap, not UTF-8, bad or too-deeply
    nested JSON, wrong shape) or names no known thread kind: such a file is NEITHER kind, so it is
    never attributed to a seat.
    Bounded read; never raises."""
    try:
        with open(path, "rb") as fh:
            raw = fh.readline(_META_CAP_BYTES + 1)
    except OSError:
        return None
    if len(raw) > _META_CAP_BYTES:
        return None
    try:
        first = json.loads(raw.decode("utf-8"))    # strict: bytes that are not UTF-8 are unreadable
    except (ValueError, RecursionError):           # (UnicodeDecodeError is a ValueError)
        return None
    if not isinstance(first, dict) or first.get("type") != "session_meta":
        return None
    meta = first.get("payload")
    if not isinstance(meta, dict):
        return None
    src = meta.get("source")
    if (meta.get("thread_source") == "subagent"
            or (isinstance(src, dict) and "subagent" in src)
            or (isinstance(src, (list, tuple)) and "subagent" in src)
            or meta.get("parent_thread_id")):
        return "subagent"
    # A main thread is shown positively: every main thread on 145 real rollouts (codex 0.148,
    # 0.150, 0.153) carries thread_source == 'user' (source is 'cli' or 'exec', so not checked).
    if meta.get("thread_source") == "user":
        return "main"
    return None


def is_subagent_rollout(path: str) -> bool:
    """True when the rollout's session_meta marks it as a SUBAGENT thread (see _rollout_kind)."""
    return _rollout_kind(path) == "subagent"


def is_main_rollout(path: str) -> bool:
    """True only when line 1 is a readable session_meta that is NOT a subagent thread. A seat's
    session must PROVE this; an unreadable rollout is never the seat's (fail closed)."""
    return _rollout_kind(path) == "main"


def _open_rollout(pid: int) -> str | None:
    """The one rollout JSONL this pid holds OPEN, else None.

    A process with zero matching FDs is not attributable.  More than one is also
    not attributable: selecting the first descriptor is an ordering accident,
    not evidence that either rollout belongs to this live session.
    """
    fd_dir = f"/proc/{pid}/fd"
    found = set()
    try:
        for fd in os.listdir(fd_dir):
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
            except OSError:
                continue
            if _ROLLOUT_SID_RE.search(target):
                found.add(target)
    except OSError:
        return None
    # A subagent's rollout is open in the same process and is never the seat's session; nor is
    # one whose session_meta cannot be read (it cannot prove it is the main thread).
    found = {t for t in found if is_main_rollout(t)}
    return next(iter(found)) if len(found) == 1 else None


def last_token_event(rollout_path: str, tail_bytes: int = TAIL_BYTES) -> dict | None:
    """Last token_count payload-info from the rollout tail, else None."""
    try:
        size = os.path.getsize(rollout_path)
        with open(rollout_path, "rb") as f:
            f.seek(max(0, size - tail_bytes))
            tail = f.read().decode(errors="replace")
    except OSError:
        return None
    best = None
    for line in tail.splitlines():
        if '"token_count"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        p = d.get("payload") or {}
        if p.get("type") == "token_count" and isinstance(p.get("info"), dict):
            best = p["info"]
    return best


def context_from_info(info: dict) -> tuple[float, int, int] | None:
    """(used_pct, used_tokens, window) from a token_count info dict, else None."""
    window = info.get("model_context_window")
    last = info.get("last_token_usage") or {}
    used = last.get("total_tokens")
    if used is None:
        it, ot = last.get("input_tokens"), last.get("output_tokens")
        if it is not None:
            used = int(it) + int(ot or 0)
    if not isinstance(window, int) or window <= 0 or used is None:
        return None
    used = int(used)
    return (min(100.0, used * 100.0 / window), used, window)


def get_codex_session_context(session_name: str) -> tuple[float, int, int] | None:
    """Widget entry point: (used_pct, tokens, limit) or None (=> --/--)."""
    pane = _pane_pid(session_name)
    if pane is None:
        return None
    pid = _codex_pid_under(pane)
    if pid is None:
        return None
    rollout = _open_rollout(pid)
    if rollout is None:
        return None
    info = last_token_event(rollout)
    if info is None:
        return None
    return context_from_info(info)
