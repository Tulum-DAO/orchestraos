"""Ack-continue, fleet layer.

A seat's first reply to a long request is a short acknowledgement whose last line is exactly ACK_MARKER (FOUNDATION,
"Acknowledge first"). The Claude Stop hook continues a Claude seat at once. This layer does it for the runtimes with
no such hook (Codex, Gemini, Grok; Claude only with ACK_FLEET_CLAUDE=1, see claude_included) from what the pane shows:

  1. On a busy -> idle transition (telemetryd's slow lane), capture the pane. If the LAST reply line above the idle
     composer is the marker, remember the reply (a hash of the rows above the composer) as PENDING.
  2. On the NEXT slow tick, if the seat is still idle and shows the same reply, inject "continue" once through the
     gateway (POST /agent-message, source mail: typed only into an idle pane; the gateway's verified inject refuses a
     menu, a running turn or a composer someone is typing in).
     With Claude opted in, a seat whose hook already continued it is busy again by then, so it is skipped.
  3. A reply fires at most once (keyed by its hash); at most ACK_CAP consecutive continues per seat, reset by any reply
     without the marker. The cap latches: every marker after it is refused until such a reply. Each continue (and each cap) writes one line to logs/ack-continue.log, the hook's format.

Never raises into its caller: telemetryd keeps classifying whatever happens here. Inert unless ACK_FLEET_ARMED=1.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time

ACK_MARKER = "⤷ continuing"
ACK_CAP = 12
BUSY = frozenset({"streaming", "computing", "stalled", "waiting_permission"})
PROMPT_GLYPHS = ("❯", "›", ">")          # claude, codex, gemini/claude-alt (wal/composer_read.py)
KEY_ROWS = 15

_SGR = re.compile(r"\033\[[0-9;?]*[A-Za-z]|\033\][^\a\033]*(?:\a|\033\\)")
_BORDER = re.compile(r"^[\s─━═╭╮╰╯│┃┄┈▔▁-]*$")
#: Rows between a reply and the composer that are chrome, not the reply: turn timers, hook summaries, tips, spinners.
_CHROME = re.compile(
    r"^\s*(?:[✻✶✳✢✽·*]\s+\S.*\b(?:for|done)\b.*"            # ✻ Worked for 8s · done 4:07 PM
    r"|●\s+Ran \d+ (?:stop )?hooks?.*"                         # ● Ran 15 stop hooks
    r"|⎿\s+.*[Hh]ook.*"                                        # ⎿  Stop hook error: continue
    r"|─\s*Worked for .*"                                     # codex: ─ Worked for 12s ─
    r"|(?:Tip|Note): .*)$")
_LEAD = re.compile(r"^[\s●•⏺⎿▌]+")


def _rows(text):
    return [_SGR.sub("", r).replace("\xa0", " ").rstrip() for r in (text or "").splitlines()]


def _composer_index(rows):
    """Index of the bottom-most column-0 prompt row (the idle composer), or None (a menu, a dialog, a dead pane)."""
    for i in range(len(rows) - 1, -1, -1):
        r = rows[i]
        if r.startswith(PROMPT_GLYPHS):
            return i
    return None


def reply_rows(text):
    """The content rows of the final reply, bottom-up order reversed back to top-down, ending at the row just above the
    composer and its chrome. [] when there is no composer."""
    rows = _rows(text)
    c = _composer_index(rows)
    if c is None:
        return []
    out = []
    for r in reversed(rows[:c]):
        if not r.strip() or _BORDER.match(r):
            if out:
                out.append("")
            continue
        if not out and _CHROME.match(r):
            continue
        out.append(r)
        if len([x for x in out if x]) >= KEY_ROWS:
            break
    return list(reversed([x for x in out if x]))


def last_reply_line(text):
    rows = reply_rows(text)
    return _LEAD.sub("", rows[-1]).strip() if rows else None


def is_ack(text):
    """True when the last line of the final reply, just above the idle composer, is exactly the marker."""
    return last_reply_line(text) == ACK_MARKER


def reply_key(text):
    return hashlib.sha256("\n".join(r.strip() for r in reply_rows(text)).encode()).hexdigest()[:16]


def capture_pane(session, timeout=3.0):
    """Visible rows of the seat's pane ('' on any failure). Exact target, outside any $TMUX."""
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    try:
        return subprocess.run(["tmux", "capture-pane", "-p", "-t", f"={session}:"], capture_output=True, text=True,
                              timeout=timeout, env=env).stdout
    except Exception:  # noqa: BLE001
        return ""


def gateway_inject(session, text="continue", *, timeout=10.0, **kw):
    """POST /agent-message as an automation actor, source mail: typed only into an idle pane, through
    gateway_deliver (the install's gateway URL and bearer). Returns (ok, detail); ok only when the gateway says
    the seat took the words, never for a refusal (busy, menu, typed text) or an unreachable gateway."""
    try:
        try:
            from scripts import gateway_deliver
        except ImportError:                  # only scripts/ on the path (e.g. `-m lineage_daemon.telemetryd`)
            import gateway_deliver
        r = gateway_deliver.deliver(session, text, source="mail", actor="automation:ack-fleet", timeout=timeout, **kw)
        return bool(r.get("delivered")), r
    except Exception as e:  # noqa: BLE001
        return False, {"error": f"{type(e).__name__}: {e}"}


def ack_log_path():
    return os.environ.get("AQD_ACK_LOG") or os.path.join(
        os.environ.get("ORCHESTRA_DIR") or os.path.expanduser("~/.orchestra"), "logs", "ack-continue.log")


def _log(session, n, capped, runtime, path=None):
    try:
        path = path or ack_log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} seat={session} session=fleet:{runtime} "
                     f"n={n} capped={'yes' if capped else 'no'}\n")
    except Exception:  # noqa: BLE001
        pass


class AckFleet:
    """Per-seat state machine, fed once per telemetryd slow tick with the seat's new status."""

    def __init__(self, *, capture=capture_pane, inject=gateway_inject, log_path=None, clock=time.time, seats="env",
                 claude="env"):
        self._seats = seat_allowlist() if seats == "env" else seats    # None = every seat
        self._claude = claude_included() if claude == "env" else bool(claude)
        self._capture = capture
        self._inject = inject
        self._log_path = log_path
        self._clock = clock
        self._prev = {}        # session -> last status seen
        self._pending = {}     # session -> reply key awaiting the confirm tick
        self._fired = {}       # session -> last reply key continued (never twice)
        self._n = {}           # session -> consecutive continues
        self._capped = set()   # sessions at the cap: latched until a reply without the marker

    def observe(self, session, runtime, status):
        """Returns "fired", "pending", "capped" or None. Never raises."""
        try:
            if self._seats is not None and session not in self._seats:
                return None
            if runtime == "claude" and not self._claude:
                return None                     # the Stop hook continues it (see claude_included)
            prev, self._prev[session] = self._prev.get(session), status
            if status != "idle":
                self._pending.pop(session, None)
                return None
            if session in self._pending:
                want = self._pending.pop(session)
                text = self._capture(session)
                if not is_ack(text) or reply_key(text) != want or self._fired.get(session) == want:
                    return None
                n = self._n.get(session, 0)
                if n >= ACK_CAP:
                    # LATCHED: the count stays at the cap, so every later marker is refused too; only a reply without
                    # the marker (below) opens it. Logged once per latch.
                    if session not in self._capped:
                        self._capped.add(session)
                        _log(session, n, True, runtime, self._log_path)
                    return "capped"
                ok, _detail = self._inject(session)
                if not ok:
                    return None
                self._fired[session] = want
                self._n[session] = n + 1
                _log(session, n + 1, False, runtime, self._log_path)
                return "fired"
            if prev not in BUSY:
                return None                     # only a busy -> idle transition is a new reply
            text = self._capture(session)
            if not is_ack(text):
                self._n.pop(session, None)      # a reply without the marker resets the run
                self._capped.discard(session)   # and opens the cap's latch
                return None
            key = reply_key(text)
            if self._fired.get(session) == key:
                return None
            self._pending[session] = key
            return "pending"
        except Exception:  # noqa: BLE001 -- the classifier must never pay for this layer
            return None


def armed(env=None):
    return (env if env is not None else os.environ).get("ACK_FLEET_ARMED") == "1"


def claude_included(env=None):
    """ACK_FLEET_CLAUDE=1: Claude seats too. Off by default: the Stop hook already continues a Claude seat, and while
    its hooks run the pane can show the reply, the marker and an idle composer for more than one slow tick, which
    would read as a second ack and send a second continue on top of the hook's."""
    return (env if env is not None else os.environ).get("ACK_FLEET_CLAUDE") == "1"


def seat_allowlist(env=None):
    """ACK_FLEET_SEATS="a,b": only these sessions are watched (a trial). Unset or empty: every seat."""
    raw = (env if env is not None else os.environ).get("ACK_FLEET_SEATS", "")
    seats = frozenset(x.strip() for x in raw.split(",") if x.strip())
    return seats or None
