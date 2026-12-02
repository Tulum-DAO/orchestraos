"""menu_card_tripwire.py: a prompt on a seat's screen with no card for it pages gm (Shaw 2026-12-01: "If there's an
in-agent menu, we need a fucking menu card").

Run by menu_bridge.py --cron each tick, after the bridge itself (also when the bridge raised). A seat counts as showing
a prompt when the detector reports a pending menu, or its screen (every live pane, whatever the detector says) shows a
numbered prompt ("Do you want to proceed", "Esc to cancel", "Enter to select", plan-mode and login/model dialogs). If
that seat has no card for it for longer than GRACE_S, gm gets ONE high-priority mail naming the seat and the prompt
text. One mail per seat per prompt: a new prompt on the same seat mails again, the same prompt never does, and a prompt
is forgotten only after ABSENT_TICKS ticks without it. Nothing here creates, changes or answers a card.

What counts as the card:
  - a detector menu: the PENDING ledger row with that menu's own op_key (menu_bridge_core.menu_op_key);
  - a detector PERMISSION prompt that carries its command: the gateway serves it at read time as a perm: row
    (watch_gateway._perm_pseudo_row; the bridge never writes one, menu_bridge_core.should_bridge). A permission prompt
    with no command is answer-in-terminal only, so it still pages;
  - a prompt read only from the screen: any pending card of the seat's.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

GRACE_S = 60
STATE_NAME = "menu-card-tripwire.json"
#: Every live pane is read, whatever the detector says (gm ruling 2026-12-02: the tripwire never trusts the detector
#: it polices). Prompt shapes: built-in permission prompts, AskUserQuestion, plan mode, login and model dialogs.
_PROMPT_RE = re.compile(r"do you want to proceed|esc to cancel|yes, and don't ask again|would you like to proceed|"
                        r"enter to select|select model|select login method", re.I)
_NUMBERED_RE = re.compile(r"^\s*[❯›>]?\s*\d+\.\s+\S", re.M)
_OPTION_LINE_RE = re.compile(r"^\s*[❯›>]?\s*\d+\.\s+\S")
_FOOTER_RE = re.compile(r"esc to cancel|enter to select|enter to confirm", re.I)
_KEEP_S = 6 * 3600          # forget a prompt this long after it was last seen, whatever else happened
ABSENT_TICKS = 3            # a prompt missing for fewer ticks than this is a flicker, not gone (bridge GRACE_TICKS)
SEND_BUDGET_S = 10.0        # stop sending for this tick once mail has taken this long
SEND_TIMEOUT_S = 8
RETRY_AFTER_S = 300         # a failed send waits this long before the seat is tried again
KILLSWITCH_SEAT = "*killswitch*"
_CODE_ROOT = Path(__file__).resolve().parent.parent


def _orch_dir() -> Path:
    try:
        import approval_config                              # noqa: PLC0415 -- the one data-dir default
    except ImportError:
        from scripts import approval_config                 # noqa: PLC0415 -- imported as a package in tests
    return Path(approval_config.orchestra_dir())


def prompt_block(text: str) -> str:
    """The prompt itself out of a screen tail: from the line above the first option of the last option group down to
    the footer (or the last option). Digits outside the option numbers are blanked, so a ticking timer or a counter
    near the prompt never makes it a new prompt."""
    lines = text.splitlines()
    opts = [i for i, ln in enumerate(lines) if _OPTION_LINE_RE.match(ln)]
    if not opts:
        return re.sub(r"\d", "#", text.strip())
    last = first = opts[-1]
    for i in reversed(opts[:-1]):
        if first - i > 3:
            break
        first = i
    top = first - 1
    while top > 0 and not lines[top].strip():
        top -= 1
    # plus the paragraph just above the question (a permission prompt's reason or command), or every Yes/No prompt
    # would be one prompt
    question, k = top, top - 1
    while k >= 0 and not lines[k].strip():
        k -= 1
    while k >= 0 and lines[k].strip() and question - k <= 8:
        top = k
        k -= 1
    bottom = last
    for j in range(last + 1, min(len(lines), last + 6)):
        if _FOOTER_RE.search(lines[j]):
            bottom = j
            break
    out = []
    for ln in lines[max(top, 0):bottom + 1]:
        m = _OPTION_LINE_RE.match(ln)
        head = ln[:m.end() - 1] if m else ""
        out.append((head + re.sub(r"\d", "#", ln[len(head):])).strip())
    return "\n".join(s for s in out if s)


def prompt_text(status: dict, capture_fn) -> tuple[str, str] | None:
    """(mail text, identity) of the prompt a seat shows, or None. The detector's pending menu first; else the seat's
    own screen, where the identity is the prompt block only (r1 S2: the 30-line tail changes under a live prompt)."""
    menu = status.get("pending_menu")
    if isinstance(menu, dict) and menu:
        opts = [f"{o.get('n')}. {o.get('label')}" for o in (menu.get("options") or []) if isinstance(o, dict)]
        text = "\n".join([str(menu.get("question") or "").strip()] + opts).strip() or "(menu with no text)"
        ctx = str(menu.get("context") or "").strip()
        return (f"{ctx}\n\n{text}" if ctx else text), re.sub(r"\d", "#", f"{ctx}\n{text}")
    screen = capture_fn() or ""
    tail = "\n".join(screen.rstrip().splitlines()[-30:])
    if _PROMPT_RE.search(tail) and _NUMBERED_RE.search(tail):
        return tail.strip(), prompt_block(tail)
    return None


def _menu_op_key(session: str, menu: dict) -> str:
    try:
        import menu_bridge_core as core                     # noqa: PLC0415
    except ImportError:
        from scripts import menu_bridge_core as core        # noqa: PLC0415
    return core.menu_op_key(session, menu.get("question") or "", menu.get("context") or "")


def pending_card_for(db_path, session: str, menu) -> bool:
    """True when the seat has a card for what it shows (see the module docstring)."""
    if isinstance(menu, dict) and menu:
        if menu.get("kind") == "permission":
            return bool(str(menu.get("context") or "").strip())
        q, args = "SELECT 1 FROM approval_requests WHERE status='pending' AND op_key=? LIMIT 1", \
            [_menu_op_key(session, menu)]
    else:
        prefix = f"menu:{session}:"
        q, args = ("SELECT 1 FROM approval_requests WHERE status='pending' "
                   "AND (from_agent=? OR substr(op_key, 1, ?)=?) LIMIT 1"), [session, len(prefix), prefix]
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3)
    try:
        return c.execute(q, args).fetchone() is not None
    finally:
        c.close()


def _capture(session: str) -> str:
    r = subprocess.run(["tmux", "capture-pane", "-p", "-t", session], capture_output=True, text=True, timeout=5)
    return r.stdout if r.returncode == 0 else ""


def send_argv(session: str, age_s: float, body_path: str) -> list[str]:
    """The msg_store call, from this install's own code root (r1 B1: never a path from one box)."""
    return [sys.executable, str(_CODE_ROOT / "msg_store.py"), "send", "--from", "menu-card-tripwire", "--to", "gm",
            "--type", "task", "--priority", "high",
            "--subject", f"MENU WITH NO CARD on {session} for {int(age_s)} s", "--body-file", body_path]


def _send_gm(session: str, text: str, age_s: float) -> bool:
    if session == KILLSWITCH_SEAT:
        body = ("MENU CARDS ARE SWITCHED OFF: the surface-pickup kill switch is on, so no menu on any seat gets a card. "
                f"Seats showing a prompt now:\n{text[:1500]}")
    else:
        body = (f"MENU WITH NO CARD: {session} has shown this prompt for {int(age_s)} s and has no pending card on "
                f"the approvals surface (Shaw ruling: every in-agent menu = a menu card).\n\nPrompt on screen:\n"
                f"{text[:1500]}\n\nAnswer it via /agent-key or the pane; the bridge defect goes to orchestraos-builder.")
    fd, path = tempfile.mkstemp(prefix="tripwire-", suffix=".txt")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(body)
        r = subprocess.run(send_argv(session, age_s, path), capture_output=True, text=True, timeout=SEND_TIMEOUT_S)
        if r.returncode != 0:
            print(f"[menu-card-tripwire] send failed rc={r.returncode}: {r.stderr.strip()[:300]}", file=sys.stderr)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[menu-card-tripwire] send failed: {e!r}", file=sys.stderr)
        return False
    finally:
        os.unlink(path)


def _save(state_path: Path, state: dict) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tripwire-", dir=state_path.parent)
        with os.fdopen(fd, "w") as fh:
            json.dump(state, fh)
        os.replace(tmp, state_path)
    except OSError:
        pass


def check(fleet: dict, now: float | None = None, *, db_path=None, state_path=None, capture_fn=None, send_fn=None,
          skip=None, killswitch: bool = False, clock=time.monotonic) -> list[str]:
    """One tick. Returns the sessions mailed about this tick. Never raises.

    skip(session) is the bridge's own skip-list (live-test and scratch seats never page). With the kill switch on,
    no menu gets a card, so instead of one page per seat gm gets one summary mail per kill-switch spell."""
    now = time.time() if now is None else now
    if db_path is None or state_path is None:
        orch = _orch_dir()
        db_path = db_path or orch / "state" / "tasks.db"
        state_path = state_path or orch / "state" / STATE_NAME
    state_path = Path(state_path)
    capture_fn = capture_fn or _capture
    send_fn = send_fn or _send_gm
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        state = {}
    mailed, showing = [], {}
    started = clock()
    for session, status in (fleet or {}).items():
        try:
            if skip is not None and skip(session):
                continue
            status = status or {}
            ent = state.get(session)
            if status.get("scan_error"):
                if ent:
                    ent["last_seen"] = now               # not looked at is not gone (r1 S3)
                continue
            found = prompt_text(status, lambda: capture_fn(session))
            if not found:
                if ent:
                    ent["absent"] = ent.get("absent", 0) + 1
                    if ent["absent"] >= ABSENT_TICKS:
                        state.pop(session, None)
                continue
            text, ident = found
            showing[session] = text
            key = hashlib.sha256(ident.encode()).hexdigest()[:16]
            if not ent or ent.get("key") != key:
                ent = state[session] = {"key": key, "first_seen": now, "mailed": False}
            ent["last_seen"], ent["absent"] = now, 0
            if killswitch or ent["mailed"] or now - ent["first_seen"] < GRACE_S or now < ent.get("retry_at", 0):
                continue
            if pending_card_for(db_path, session, status.get("pending_menu")):
                continue
            if clock() - started > SEND_BUDGET_S:
                continue                                 # r1 S6: the rest wait for the next tick
            if send_fn(session, text, now - ent["first_seen"]):
                ent["mailed"] = True
                mailed.append(session)
            else:
                ent["retry_at"] = now + RETRY_AFTER_S
        except Exception:  # noqa: BLE001 -- one seat never stops the tick
            continue
    if killswitch:
        ks = state.get(KILLSWITCH_SEAT) or {}
        if showing and not ks.get("mailed"):
            summary = "\n\n".join(f"{s}:\n{t[:300]}" for s, t in sorted(showing.items()))
            ks = {"mailed": bool(send_fn(KILLSWITCH_SEAT, summary, 0)), "first_seen": now}
            if ks["mailed"]:
                mailed.append(KILLSWITCH_SEAT)
        ks["last_seen"] = now
        state[KILLSWITCH_SEAT] = ks
    else:
        state.pop(KILLSWITCH_SEAT, None)
    state = {s: e for s, e in state.items() if now - e.get("last_seen", now) < _KEEP_S}
    _save(state_path, state)
    return mailed
