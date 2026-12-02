"""menu_card_tripwire.py: a prompt on a seat's screen with no card for it pages gm (Shaw 2026-12-01: "If there's an
in-agent menu, we need a fucking menu card").

Run by menu_bridge.py --cron each tick, after the bridge itself. A seat counts as showing a prompt when the detector
reports a pending menu, or its screen (every live pane, whatever the detector says) shows a numbered prompt ("Do you
want to proceed", "Esc to cancel", "Enter to select", plan-mode and login/model dialogs). If that seat has no PENDING card for longer than GRACE_S, gm gets ONE high-priority mail
naming the seat and the prompt text. One mail per seat per prompt: a new prompt on the same seat mails again, the same
prompt never does. Nothing here creates, changes or answers a card.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

GRACE_S = 60
STATE_NAME = "menu-card-tripwire.json"
#: Every live pane is read, whatever the detector says (gm ruling 2026-12-02: the tripwire never trusts the detector
#: it polices; a SUBAGENT's built-in prompt left pm-intentmagic "thinking" with no pending menu on 2026-12-01).
#: Prompt shapes: built-in permission prompts, AskUserQuestion, plan mode, login and model dialogs (with numbered options).
_PROMPT_RE = re.compile(r"do you want to proceed|esc to cancel|yes, and don't ask again|would you like to proceed|"
                        r"enter to select|select model|select login method", re.I)
_NUMBERED_RE = re.compile(r"^\s*[❯›>]?\s*\d+\.\s+\S", re.M)
_KEEP_S = 6 * 3600          # forget a prompt this long after it was last seen


def _orch_dir() -> Path:
    return Path(os.environ.get("ORCHESTRA_DIR") or Path.home() / ".orchestra")


def prompt_text(status: dict, capture_fn) -> str | None:
    """The prompt a seat shows, or None. The detector's pending menu first; else the seat's own screen."""
    menu = status.get("pending_menu")
    if isinstance(menu, dict) and menu:
        opts = [f"{o.get('n')}. {o.get('label')}" for o in (menu.get("options") or []) if isinstance(o, dict)]
        return "\n".join([str(menu.get("question") or "").strip()] + opts).strip() or "(menu with no text)"
    screen = capture_fn() or ""
    tail = "\n".join(screen.rstrip().splitlines()[-30:])
    if _PROMPT_RE.search(tail) and _NUMBERED_RE.search(tail):
        return tail.strip()
    return None


def pending_card_for(db_path, session: str, menu_only: bool) -> bool:
    """True when the seat has a PENDING card for what it shows: a menu bridged from its pane when the detector sees a
    menu (any other card of the seat's does not answer it), else any pending card of the seat's."""
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3)
    try:
        if menu_only:
            q, args = "SELECT 1 FROM approval_requests WHERE status='pending' AND op_key LIKE ? LIMIT 1", \
                [f"menu:{session}:%"]
        else:
            q, args = ("SELECT 1 FROM approval_requests WHERE status='pending' AND (from_agent=? OR op_key LIKE ?) "
                       "LIMIT 1"), [session, f"menu:{session}:%"]
        return c.execute(q, args).fetchone() is not None
    finally:
        c.close()


def _capture(session: str) -> str:
    r = subprocess.run(["tmux", "capture-pane", "-p", "-t", session], capture_output=True, text=True, timeout=5)
    return r.stdout if r.returncode == 0 else ""


def _send_gm(session: str, text: str, age_s: float) -> bool:
    body = (f"MENU WITH NO CARD: {session} has shown this prompt for {int(age_s)} s and has no pending card on the "
            f"approvals surface (Shaw ruling: every in-agent menu = a menu card).\n\nPrompt on screen:\n{text[:1500]}\n\n"
            f"Answer it via /agent-key or the pane; the bridge defect goes to orchestraos-builder.")
    fd, path = tempfile.mkstemp(prefix="tripwire-", suffix=".txt")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(body)
        store = Path.home() / "scripts" / "agent-orchestra" / "msg_store.py"
        r = subprocess.run(["python3", str(store), "send", "--from", "menu-card-tripwire", "--to", "gm",
                            "--type", "task", "--priority", "high",
                            "--subject", f"MENU WITH NO CARD on {session} for {int(age_s)} s",
                            "--body-file", path], capture_output=True, text=True, timeout=30)
        return r.returncode == 0
    finally:
        os.unlink(path)


def check(fleet: dict, now: float | None = None, *, db_path=None, state_path=None,
          capture_fn=None, send_fn=None) -> list[str]:
    """One tick. Returns the sessions mailed about this tick. Never raises."""
    now = time.time() if now is None else now
    orch = _orch_dir()
    db_path = db_path or orch / "state" / "tasks.db"
    state_path = Path(state_path or orch / "state" / STATE_NAME)
    capture_fn = capture_fn or _capture
    send_fn = send_fn or _send_gm
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        state = {}
    mailed = []
    for session, status in (fleet or {}).items():
        try:
            text = prompt_text(status or {}, lambda: capture_fn(session))
            if not text:
                state.pop(session, None)
                continue
            key = hashlib.sha256(text.encode()).hexdigest()[:16]
            ent = state.get(session)
            if not ent or ent.get("key") != key:
                ent = state[session] = {"key": key, "first_seen": now, "mailed": False}
            ent["last_seen"] = now
            if ent["mailed"] or now - ent["first_seen"] < GRACE_S:
                continue
            menu = (status or {}).get("pending_menu")
            if pending_card_for(db_path, session, menu_only=isinstance(menu, dict) and bool(menu)):
                continue
            if send_fn(session, text, now - ent["first_seen"]):
                ent["mailed"] = True
                mailed.append(session)
        except Exception:  # noqa: BLE001 -- one seat never stops the tick
            continue
    state = {s: e for s, e in state.items() if now - e.get("last_seen", now) < _KEEP_S}
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, state_path)
    except OSError:
        pass
    return mailed
