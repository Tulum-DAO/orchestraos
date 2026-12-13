"""Tell a seat (gm by default) when Jev's provider cannot answer, at most once an hour.

Without this a credit outage (HTTP 402 for days) was silent: interactive seats fail open and say nothing, and a
headless run that fails closed just stops. The mail names the error class and status only: never a command, a path or
any tool output.

Environment:
  JEV_ALARM_TO      the seat that gets the mail, default "gm"; "off" sends nothing
  JEV_ALARM_STATE   the file that remembers the last alarm, default $ORCHESTRA_DIR/state/jev/provider-alarm.json
  ORCHESTRA_ROOT    the code checkout holding msg_store.py (else this tree's own root)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

EVERY_S = 3600.0
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def state_path() -> str:
    explicit = os.environ.get("JEV_ALARM_STATE")
    if explicit:
        return explicit
    base = os.environ.get("ORCHESTRA_DIR") or os.path.expanduser("~/.orchestra")
    return os.path.join(base, "state", "jev", "provider-alarm.json")


def _msg_store() -> str | None:
    for root in (os.environ.get("ORCHESTRA_ROOT"), ROOT):
        if root and os.path.isfile(os.path.join(root, "msg_store.py")):
            return os.path.join(root, "msg_store.py")
    return None


def _send(to: str, subject: str, body: str) -> bool:
    """Start the msg_store send and do not wait for it: a hook must never stall on mail."""
    store = _msg_store()
    if not store:
        return False
    try:
        subprocess.Popen([sys.executable, store, "send", "--from", "jev-guard", "--to", to, "--type", "alert",
                          "--priority", "high", "--subject", subject, "--body", body],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True
    except OSError:
        return False


def describe(err: BaseException) -> str:
    status = getattr(err, "status", None)
    return f"{type(err).__name__}" + (f" HTTP {status}" if status else "")


def provider_error(err: BaseException) -> None:
    """Note one provider error; mail the alarm seat when the last alarm is an hour old or more. Never raises."""
    to = (os.environ.get("JEV_ALARM_TO") or "gm").strip()
    if not to or to == "off":
        return
    path = state_path()
    now = time.time()
    try:
        with open(path, encoding="utf-8") as fh:
            last = float(json.load(fh).get("last") or 0)
    except (OSError, ValueError, AttributeError, TypeError):
        last = 0.0
    if now - last < EVERY_S:
        return
    try:   # mark first, so the many hooks of one busy minute send one mail between them
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"last": now, "error": describe(err)}, fh)
        os.replace(tmp, path)
    except OSError:
        return   # cannot remember it: stay quiet rather than mail on every tool call
    what = describe(err)
    _send(to, f"Jev provider failing: {what}",
          f"Jev's provider could not answer ({what}). Until it answers, interactive seats run unscreened (fail open) and "
          f"unattended runs stop at their first screened call (fail closed). Next alarm in an hour if it is still "
          f"failing. Error: {what}.")
