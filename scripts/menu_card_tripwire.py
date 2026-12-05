"""menu_card_tripwire.py: a prompt on a seat's screen with no card for it pages gm (Shaw 2026-12-01: "If there's an
in-agent menu, we need a fucking menu card").

Run by menu_bridge.py --cron each tick, after the bridge itself (also when the bridge raised). Every live pane is read,
whatever the detector says. A seat shows a prompt when its screen ends in a numbered prompt with its footer ("Do you
want to proceed", "Esc to cancel", "Enter to select", plan-mode and login/model dialogs), or the detector reports a
pending menu. If that seat has no card for it for longer than GRACE_S, gm gets ONE high-priority mail naming the seat
and the prompt text. One mail per seat per prompt: a new prompt on the same seat mails again, the same prompt never
does, and a prompt is forgotten only after ABSENT_TICKS ticks without it. Nothing here creates, changes or answers a
card.

What counts as the card:
  - a detector menu: the PENDING ledger row with that menu's own op_key (menu_bridge_core.menu_op_key);
  - a detector PERMISSION prompt: the gateway's read-time perm: row (the bridge never ledgers one), but only when a
    device can answer it (not watch_gateway._terminal_only: it shows its command and is not a codex menu) AND the
    gateway's own instance ledger shows its scan put the row on the approvals feed within SERVED_WINDOW_S (a client
    poll or the gateway's own attention tick; it does not prove a device fetched it). No such scan = no evidence = it
    pages. Each prompt counted this way is logged once with how long ago the gateway last had it on the feed;
  - a prompt read only from the screen: a pending menu card of the seat's.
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
_PROMPT_RE = re.compile(r"do you want to proceed|esc to cancel|yes, and don't ask again|would you like to proceed|"
                        r"enter to select|select model|select login method", re.I)
_OPTION_LINE_RE = re.compile(r"^\s*[❯›>]?\s*\d+\.\s+\S")
_FOOTER_RE = re.compile(r"esc to cancel|enter to select|enter to confirm", re.I)
_SELECTED_RE = re.compile(r"^\s*[❯›>]\s*\d+\.\s+\S")      # the highlighted option of a live menu
_COMPOSER_RE = re.compile(r"^\s*[❯>]\s*$")                    # an empty input box: the seat is at its prompt
#: Lines that end the prompt's context going up: a frame rule, the transcript's tool and result lines, a spinner.
_ABOVE_STOP_RE = re.compile(r"^\s*(?:[─━]{3,}|[╭╰]|[●⎿✻✶✳✢✽·*]\s)")
_DASHED_RE = re.compile(r"^\s*[╌]{3,}\s*$")
_MARK_RE = re.compile(r"^\s*[❯›>]?\s*(\d+)\.\s*(?:\[[ xX✔✓]?\]\s*)?")   # highlight + checkbox state are not identity
_OPTION_N_RE = re.compile(r"^\s*[❯›>]?\s*(\d+)\.\s+\S")
#: A ticking counter in brackets, "(12s · 340 tokens)": the only digits that are not identity (r4 SF1).
#: Redrawn per row and per width, never identity (r5 SF-A): whitespace, box borders and rules.
_LAYOUT_RE = re.compile(r"[\s│┃─━╌╭╮╰╯┌┐└┘├┤]+")
_TICK_RE = re.compile(r"\([^()]*\d+(?:\.\d+)?\s*(?:ms|s|m|h|k?\s*tokens)\b[^()]*\)")
#: Grok Build's directory-trust prompt (grok 1.0.98, fixtures/grok/trust_prompt_1.0.98.pane.txt): a centred question,
#: the directory, and two choices drawn as "Yes, proceed  y" / "No, quit  n". No number, no footer: the numbered-prompt
#: test never sees it, and grok seats report no detector menu ("menus: unsupported (grok)").
_GROK_TRUST_Q = "do you trust the contents of this directory?"
_GROK_YES_RE = re.compile(r"^(\s*)Yes, proceed\s+y\s*$")
_GROK_NO_RE = re.compile(r"^(\s*)No, quit\s+n\s*$")
_GROK_Q_ABOVE = 8           # the question sits within this many NON-BLANK lines above the choices (the path can wrap)
_KEEP_S = 6 * 3600         # forget a prompt this long after it was last seen, whatever else happened
ABSENT_TICKS = 3            # a prompt missing for fewer ticks than this is a flicker, not gone (bridge GRACE_TICKS)
FOOTER_WITHIN = 8           # the prompt's footer or last option sits within this many non-blank lines of the bottom
SEND_BUDGET_S = 10.0        # stop sending for this tick once mail has taken this long
SEND_TIMEOUT_S = 8
RETRY_AFTER_S = 300         # a failed send waits this long before it is tried again
SERVED_WINDOW_S = 180       # a perm: row the gateway had on its feed this recently counts as the card
KILLSWITCH_SEAT = "*killswitch*"
_CODE_ROOT = Path(__file__).resolve().parent.parent


def _orch_dir() -> Path:
    try:
        import approval_config                              # noqa: PLC0415 -- the one data-dir default
    except ImportError:
        from scripts import approval_config                 # noqa: PLC0415 -- imported as a package in tests
    return Path(approval_config.orchestra_dir())


def _core():
    try:
        import menu_bridge_core as core                     # noqa: PLC0415
    except ImportError:
        from scripts import menu_bridge_core as core        # noqa: PLC0415
    return core


# The gateway's own rules, restated here because importing watch_gateway costs this 60 s cron 2-3 s and 160 MB.
# test_menu_card_tripwire pins each one against watch_gateway, so they cannot drift apart unseen.
PERM_INSTANCE_LEDGER = _CODE_ROOT / "state" / "perm-instance-ledger.json"     # watch_gateway._PERM_INSTANCE_LEDGER


def perm_digest(session: str, question: str, context: str = "") -> str:
    """watch_gateway._perm_digest."""
    return hashlib.sha256((session + "|" + _core().menu_identity(question, context)).encode()).hexdigest()[:16]


def terminal_only(menu) -> bool:
    """watch_gateway._terminal_only: a permission prompt with no command shown, or any codex menu."""
    if not isinstance(menu, dict):
        return False
    contextless = menu.get("kind") == "permission" and not str(menu.get("context") or "").strip()
    return contextless or menu.get("menu_family") == "codex" or menu.get("answer_in_terminal") is True


def screen_prompt(screen: str) -> str | None:
    """The prompt at the bottom of a pane, or None. A prompt phrase and a numbered option are not enough on their own
    (an agent's reply can say both): the menu's footer or its highlighted option must be among the last FOOTER_WITHIN
    non-blank lines, where a menu that replaced the composer sits, and no empty composer may be there."""
    lines = [ln for ln in (screen or "").rstrip().splitlines()]
    grok = _grok_trust_prompt(lines)
    if grok:
        return grok
    tail = "\n".join(lines[-30:])
    if not _PROMPT_RE.search(tail):
        return None
    bottom = [ln for ln in lines if ln.strip()][-FOOTER_WITHIN:]
    if any(_COMPOSER_RE.match(ln) for ln in bottom):
        return None
    if not any(_FOOTER_RE.search(ln) or _SELECTED_RE.match(ln) for ln in bottom):
        return None
    if not any(_OPTION_LINE_RE.match(ln) for ln in lines[-30:]):
        return None
    return tail.strip()


def _grok_trust_prompt(lines: list[str]) -> str | None:
    """Grok's trust prompt at the bottom of a pane: the question down to its last choice, or None.
    The choices are exactly "Yes, proceed  y" then "No, quit  n" on consecutive lines at one indent, both among the
    last FOOTER_WITHIN non-blank lines (below them only grok's version line), with no empty composer there. The
    question is a line of its own (or one wrapped onto two lines) within _GROK_Q_ABOVE non-blank lines above them.
    So a reply that quotes the prompt inside other text, a prompt already answered and scrolled up, or another
    grok dialog ("No, cancel") is not one."""
    bottom = [i for i, ln in enumerate(lines) if ln.strip()][-FOOTER_WITHIN:]
    if any(_COMPOSER_RE.match(lines[i]) for i in bottom):
        return None
    nos = [i for i, ln in enumerate(lines) if _GROK_NO_RE.match(ln)]
    if not nos or nos[-1] < 1:
        return None
    last = nos[-1]
    yes, no = _GROK_YES_RE.match(lines[last - 1]), _GROK_NO_RE.match(lines[last])
    if not yes or yes.group(1) != no.group(1) or last - 1 not in bottom:
        return None
    above = [k for k in range(last - 2, -1, -1) if lines[k].strip()][:_GROK_Q_ABOVE]
    for n, k in enumerate(above):
        text = lines[k].strip().lower()
        if text == _GROK_TRUST_Q:
            return "\n".join(lines[k:last + 1]).strip()
        if n + 1 < len(above) and f"{lines[above[n + 1]].strip()} {lines[k].strip()}".lower() == _GROK_TRUST_Q:
            return "\n".join(lines[above[n + 1]:last + 1]).strip()     # the question wrapped onto two lines
    return None


def prompt_block(text: str) -> str:
    """The prompt's identity out of a screen tail: every line above the question up to a frame rule or a
    transcript/spinner line (its command and reason), the question and its options, with whitespace, box borders,
    rules, highlight and checkbox state dropped, so a re-wrap, a redraw at another width or a moved highlight is the
    same prompt (r4 SF2, r5 SF-A).
    Digits are kept (two commands that differ in a number are two prompts, r4 SF1); only a ticking counter in
    brackets is blanked."""
    lines = text.splitlines()
    opts = [(i, int(m.group(1))) for i, ln in enumerate(lines) if (m := _OPTION_N_RE.match(ln))]
    if not opts:
        return _LAYOUT_RE.sub("", _TICK_RE.sub("(#)", text))
    last, want = opts[-1][0], opts[-1][1] - 1
    first = last
    for i, n in reversed(opts[:-1]):                     # the option block is 1..N counted back from the last one,
        if want < 1 or n != want:                        # however far a wrapped label pushes them apart
            break
        first, want = i, want - 1
    top = first - 1
    while top > 0 and not lines[top].strip():
        top -= 1
    k = top - 1
    while k >= 0 and not _ABOVE_STOP_RE.match(lines[k]):
        if lines[k].strip():
            top = k
        k -= 1
    out = []
    for ln in lines[max(top, 0):last + 1]:               # up to the last option: a footer re-wraps with the width
        if _DASHED_RE.match(ln):
            continue
        mk = _MARK_RE.match(ln) if _OPTION_LINE_RE.match(ln) else None
        line = (mk.group(1) + "." + ln[mk.end():]) if mk else ln
        out.append(_LAYOUT_RE.sub("", _TICK_RE.sub("(#)", line)))
    return "".join(out)                                  # a re-wrap or resize is the same prompt (menu_identity)


def _menu_text(menu: dict) -> str:
    opts = [f"{o.get('n')}. {o.get('label')}" for o in (menu.get("options") or []) if isinstance(o, dict)]
    text = "\n".join([str(menu.get("question") or "").strip()] + opts).strip() or "(menu with no text)"
    ctx = str(menu.get("context") or "").strip()
    return f"{ctx}\n\n{text}" if ctx else text


def prompt_text(status: dict, capture_fn) -> tuple[str, str] | None:
    """(mail text, identity) of the prompt a seat shows, or None. The screen comes first, so one prompt keeps one
    identity whether or not the detector saw it this tick (r2 SF3); a detector menu the screen test does not
    recognise is still a prompt, keyed on its own text."""
    found = screen_prompt(capture_fn() or "")
    if found:
        return found, "screen\n" + prompt_block(found)
    menu = status.get("pending_menu")
    if isinstance(menu, dict) and menu:
        text = _menu_text(menu)
        return text, "menu\n" + _TICK_RE.sub("(#)", text)
    return None


def _menu_op_key(session: str, menu: dict) -> str:
    return _core().menu_op_key(session, menu.get("question") or "", menu.get("context") or "")


def perm_served_age(session: str, menu: dict, now: float) -> float | None:
    """Seconds since the gateway last served this permission prompt as a perm: row (its instance ledger), or None
    when it has no record of serving it."""
    digest = perm_digest(session, menu.get("question") or "", menu.get("context") or "")
    try:
        ent = json.loads(Path(PERM_INSTANCE_LEDGER).read_text()).get(f"{session}|{digest}")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(ent, dict) or ent.get("phase") == "gone" or not ent.get("last_present_ts"):
        return None
    return max(0.0, now - float(ent["last_present_ts"]))


def device_answerable(menu: dict) -> bool:
    """A permission prompt a device may answer: the gateway's own rule (it shows its command; not a codex menu)."""
    return not terminal_only(menu)


def card_for(db_path, session: str, menu, now: float, served_fn=None) -> str | None:
    """What answers the prompt the seat shows, as a short label for the log, or None (see the module docstring)."""
    if isinstance(menu, dict) and menu:
        if menu.get("kind") == "permission":
            if not device_answerable(menu):
                return None
            age = (served_fn or perm_served_age)(session, menu, now)
            return f"perm: row on the gateway feed {int(age)} s ago" if age is not None and age <= SERVED_WINDOW_S else None
        q, args = "SELECT 1 FROM approval_requests WHERE status='pending' AND op_key=? LIMIT 1", \
            [_menu_op_key(session, menu)]
    else:
        prefix = f"menu:{session}:"
        q, args = ("SELECT 1 FROM approval_requests WHERE status='pending' AND kind='menu' "
                   "AND substr(op_key, 1, ?)=? LIMIT 1"), [len(prefix), prefix]
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3)
    try:
        return "ledger card" if c.execute(q, args).fetchone() is not None else None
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


def summary_tail(text: str) -> str:
    """A seat's part of the kill-switch summary: the END of its prompt text, where the question and options are."""
    return text[-300:]


def page_body(session: str, text: str, age_s: float) -> str:
    """The mail text. The screen tail runs top to bottom, so a cut keeps its end: the question and the options
    (r6 LOW 6)."""
    if session == KILLSWITCH_SEAT:
        return ("MENU CARDS ARE SWITCHED OFF: the surface-pickup kill switch is on or the pickup is disabled, so no "
                "menu gets a menu card (permission prompts still page one by one when the gateway has no row up). "
                f"Seats showing a prompt now:\n{text[:1500]}")       # one tail per seat already (summary_tail)
    return (f"MENU WITH NO CARD: {session} has shown this prompt for {int(age_s)} s with no card for it (no pending "
            f"card, or no sign the gateway has its permission row on the feed). Shaw ruling: every in-agent menu = "
            f"a menu card.\n\nPrompt on screen:\n"
            f"{text[-1500:]}\n\nAnswer it via /agent-key or the pane; the bridge defect goes to orchestraos-builder.")


def _send_gm(session: str, text: str, age_s: float) -> bool:
    body = page_body(session, text, age_s)
    path = None
    try:
        fd, path = tempfile.mkstemp(prefix="tripwire-", suffix=".txt")
        with os.fdopen(fd, "w") as fh:
            fh.write(body)
        r = subprocess.run(send_argv(session, age_s, path), capture_output=True, text=True, timeout=SEND_TIMEOUT_S)
        if r.returncode != 0:
            print(f"[menu-card-tripwire] send failed rc={r.returncode}: {(r.stderr or r.stdout).strip()[:300]}",
                  file=sys.stderr)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[menu-card-tripwire] send failed: {e!r}", file=sys.stderr)
        return False
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def _save(state_path: Path, state: dict) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tripwire-", dir=state_path.parent)
        with os.fdopen(fd, "w") as fh:
            json.dump(state, fh)
        os.replace(tmp, state_path)
    except OSError:
        pass


def _load(state_path: Path) -> dict:
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        return {}
    return {s: e for s, e in state.items() if isinstance(e, dict)} if isinstance(state, dict) else {}


def check(fleet: dict, now: float | None = None, *, db_path=None, state_path=None, capture_fn=None, send_fn=None,
          skip=None, killswitch: bool = False, clock=time.monotonic, served_fn=None, log=None) -> list[str]:
    """One tick. Returns the sessions mailed about this tick. Never raises.

    skip(session) is the bridge's own skip-list (live-test and scratch seats never page). With the kill switch on (or
    the pickup disabled), no menu gets a card, so instead of one page per seat gm gets one summary mail per spell."""
    now = time.time() if now is None else now
    log = log or (lambda msg: print(f"[menu-card-tripwire] {msg}"))
    try:
        if db_path is None or state_path is None:
            orch = _orch_dir()
            db_path = db_path or orch / "state" / "tasks.db"
            state_path = state_path or orch / "state" / STATE_NAME
        state_path = Path(state_path)
        state = _load(state_path)
    except Exception as e:  # noqa: BLE001
        log(f"error before the tick: {e!r}")
        return []
    capture_fn = capture_fn or _capture
    send_fn = send_fn or _send_gm
    mailed, showing, errors = [], {}, []
    send_spent = 0.0
    for session, status in (fleet or {}).items():
        try:
            if skip is not None and skip(session):
                continue
            status = status or {}
            ent = state.get(session)
            found = prompt_text(status, lambda: capture_fn(session))
            if not found:
                if ent and status.get("scan_error"):
                    ent["last_seen"] = now               # the detector did not look: not gone (r1 S3)
                elif ent:
                    ent["absent"] = ent.get("absent", 0) + 1
                    if ent["absent"] >= ABSENT_TICKS:
                        state.pop(session, None)
                continue
            text, ident = found
            key = hashlib.sha256(ident.encode()).hexdigest()[:16]
            if not ent or ent.get("key") != key:
                ent = state[session] = {"key": key, "first_seen": now, "mailed": False}
            ent["last_seen"], ent["absent"] = now, 0
            menu = status.get("pending_menu")
            if isinstance(menu, dict) and menu:
                ent["menu"] = menu
            menu = menu if isinstance(menu, dict) and menu else ent.get("menu")
            # The kill switch stops menu cards, not the gateway's perm: rows: those still page per seat (r4 SF3).
            perm = isinstance(menu, dict) and menu.get("kind") == "permission"
            if killswitch and not perm:
                if now - ent["first_seen"] >= GRACE_S:
                    showing[session] = (text, ent["key"])   # the summary: menus up past their grace (r5 SF-B)
                continue
            if ent["mailed"] or now - ent["first_seen"] < GRACE_S or now < ent.get("retry_at", 0):
                continue
            card = card_for(db_path, session, menu, now, served_fn)
            if card:
                if ent.get("card") != card.split(" ")[0]:
                    ent["card"] = card.split(" ")[0]
                    log(f"{session}: prompt is carded ({card})")
                continue
            if send_spent > SEND_BUDGET_S:
                continue                                 # r1 S6: the rest wait for the next tick
            t0 = clock()
            ok = send_fn(session, text, now - ent["first_seen"])
            send_spent += clock() - t0
            if ok:
                ent["mailed"] = True
                mailed.append(session)
            else:
                ent["retry_at"] = now + RETRY_AFTER_S
        except Exception as e:  # noqa: BLE001 -- one seat never stops the tick
            errors.append(f"{session}: {e!r}"[:200])
            continue
    if errors:
        log(f"{len(errors)} seat(s) not checked: {'; '.join(errors[:5])}")
    try:
        state = _after_seats(state, showing, now, killswitch, send_fn, mailed)
    except Exception as e:  # noqa: BLE001 -- a bad entry must not stop every later tick (r5 LOW 6)
        log(f"error after the seats: {e!r}; the summary state is reset")
        state.pop(KILLSWITCH_SEAT, None)
        state = {s: e for s, e in state.items() if isinstance(e.get("last_seen", now), (int, float))}
    _save(state_path, state)
    return mailed


def _after_seats(state: dict, showing: dict, now: float, killswitch: bool, send_fn, mailed: list) -> dict:
    """The kill-switch summary and the prune, after every seat was looked at."""
    if killswitch:
        ks = state.get(KILLSWITCH_SEAT) or {}
        shown = {f"{s}|{k}" for s, (_, k) in showing.items()}
        new = shown - set(ks.get("prompts") or [])        # a seat + prompt not in a summary yet is news (r6 SF-1)
        if new and now >= ks.get("retry_at", 0):
            summary = "\n\n".join(f"{s}:\n{summary_tail(t)}" for s, (t, _) in sorted(showing.items()))
            if send_fn(KILLSWITCH_SEAT, summary, 0):
                ks["mailed"], ks["prompts"] = True, sorted(set(ks.get("prompts") or []) | shown)
                mailed.append(KILLSWITCH_SEAT)
            else:
                ks["retry_at"] = now + RETRY_AFTER_S
        ks["last_seen"] = now
        state[KILLSWITCH_SEAT] = ks
    else:
        state.pop(KILLSWITCH_SEAT, None)
    return {s: e for s, e in state.items() if now - e.get("last_seen", now) < _KEEP_S}
