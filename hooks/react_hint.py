"""react_hint.py — a seat that reacted to the operator's message is told so, once, inside its running turn (gm msg_0d00c659,
the operator 12-08: a reaction and the same emoji opening the reply is "not okay").

The react decider (api/src/services/react-decider.ts) puts the seat's emoji on the operator's message about a second after
pickup and writes <data dir>/state/react-decider/last/<session>.json ({agent, ref, emoji, at}). Called from
state-event-hook.py on every PostToolUse, this returns one line for the hook's additionalContext the first time a tool
call ends after that write: the seat knows it already reacted, so it neither repeats the emoji nor narrates it.

  once       the line names the ref; a marker beside the file (<session>.hinted = that ref) keeps it from repeating
  fresh      a reaction older than FRESH_S is not news (a later turn): nothing
  robust     any error is no line; the reply-side strip (api/src/lib/reaction-echo.ts) still removes an echo
A reply with no tool call before it never reaches this hook: the strip is what covers it.
"""
import calendar
import json
import os
import re
import time

FRESH_S = 600


def _safe_sid(sid):
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(sid or ""))


def run(data_dir, session_id, now=None):
    """The hint line for this session's newest reaction, or None. Marks it given."""
    sid = _safe_sid(session_id)
    if not sid:
        return None
    base = os.path.join(data_dir, "state", "react-decider", "last")
    path = os.path.join(base, sid + ".json")
    try:
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
    except (OSError, ValueError):
        return None
    ref, emoji = str(rec.get("ref") or ""), str(rec.get("emoji") or "")
    if not ref or not emoji:
        return None
    try:
        at = calendar.timegm(time.strptime(str(rec.get("at", ""))[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, OverflowError):
        return None
    if (time.time() if now is None else now) - at > FRESH_S:
        return None
    marker = os.path.join(base, sid + ".hinted")
    try:
        with open(marker, encoding="utf-8") as fh:
            if fh.read().strip() == f"{ref} {emoji}":
                return None
    except OSError:
        pass
    try:
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write(f"{ref} {emoji}")
    except OSError:
        return None   # cannot mark it: say nothing rather than say it on every tool call
    return (f"[react-decider] You already reacted {emoji} to the operator's latest message. Do not repeat that emoji "
            f"or mention the reaction in your reply; start with the words.")
