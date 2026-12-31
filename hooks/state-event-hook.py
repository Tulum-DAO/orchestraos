#!/usr/bin/env python3
"""state-event-hook.py — Claude Code hook: push-based agent-state ground truth.

Installed by `orchestra init` into ~/.claude/settings.json for UserPromptSubmit, PreToolUse,
PostToolUse, PostToolUseFailure, PermissionDenied, Stop, SessionStart, SessionEnd, Notification and
SubagentStop (a subagent's end: never the parent's turn state, docstring SUBAGENTS). Writes one small
JSON per tmux pane to state/agent-events/panes/<pane>.json — truth the TUI
cannot lie about (see docs/agent-state-truth-audit.md, Tier 0). Consumed by
scripts/agent-status.py.

Also keeps state/agent-events/calls/<pane>.json: the pane's OPEN tool calls
{tool_use_id: {tool, ts, questions?, file?}} (menu instance identity, DEC-1791405753559307
phase 0). PreToolUse adds; PostToolUse, PostToolUseFailure and PermissionDenied drop;
SessionStart / SessionEnd clear. Stop does NOT clear: background
subagents outlive the main agent's Stop, and clearing their calls let a later same-tool
call own their menu. A call that never closes (denied, interrupted) lingers until the TTL;
that can only make a menu ambiguous (no instance), never give it a wrong one. A menu on screen is
stamped with the id of the ONE open call that matches it (scripts/menu_instance.py).

HARD CONTRACT: always exit 0, never print to stdout (UserPromptSubmit stdout is
injected as context; PreToolUse/Stop exit 2 would block the agent). Fail silent.
ONE EXCEPTION, PostToolUse only: when the react decider has just put this seat's emoji on the operator's message,
the hook prints the CLI's hookSpecificOutput JSON with one line saying so as additionalContext (hooks/react_hint.py),
so the reply neither repeats nor narrates the reaction. Nothing else is ever printed.

SUBAGENTS: a subagent's own hook events carry `agent_id` (+ `agent_type`). Measured on the CLI 2.1.284
(2026-12-31, lab sessions with a background general-purpose subagent): its PreToolUse, PostToolUse,
PermissionRequest and SubagentStop carried agent_id; the main agent's UserPromptSubmit (its own and a
<task-notification>), PreToolUse, PostToolUse and Stop did not, and NEITHER DID the permission Notification
raised for the subagent's dialog ("Claude needs your permission", notification_type permission_prompt).
Subagent events still feed the open-call map (a subagent's menu needs its instance) but never write the
parent's turn state: after gm's Stop its background subagent's Bash rewrote the pane to working/Bash and
agent-status reported "Active turn (Bash)" on an idle seat (gm msg_2c8dc461). Nor do they take the react
hint, which is told once and is the main agent's.
THE DIALOG: a permission Notification (from either agent: it does not say which) writes waiting_permission
and keeps the record it replaced as `prev` (a second notice keeps the first one's). A subagent's next
PreToolUse / PostToolUse / PostToolUseFailure / PermissionDenied puts `prev` back while the pane still holds
that waiting record: the dialog is answered (Yes: its PostToolUse; measured). A "No" fired no subagent tool
event, only SubagentStop, and a parent event follows it (the finished background job's notice, or the Agent
call's own PostToolUse), which overwrites the record as any parent event does. A parallel subagent's call
can end the record while a dialog is still up; the screen still shows that dialog, and every reader lets
a screen-read dialog win over the hook. Without this, every later subagent event being skipped left the
pane waiting for HOOK_WAITING_TTL_S after the answer (review r1, r2 on #1003). The notice fires ~6 s after
the dialog appears (an answer within seconds fired none at all); one that lands after the answer leaves
the record until that subagent's next call or the parent's next event (review r3).
"""
import fcntl
import json
import os
import sys
import tempfile
import time


def _default_data_dir():
    """The install's data dir when no ORCHESTRA_DIR was baked into the hook command: the ONE default,
    orchestra_cli.settings.data_dir (data-dir sweep S5), imported from this hook's checkout only then."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.append(root)
    from orchestra_cli.settings import data_dir
    return str(data_dir())


_DATA = os.environ.get("ORCHESTRA_DIR") or os.environ.get("ORCH_DIR") or _default_data_dir()
EVENTS_DIR = os.environ.get("ORCH_EVENTS_DIR", os.path.join(_DATA, "state", "agent-events", "panes"))

CALLS_DIR = os.environ.get(
    "ORCH_CALLS_DIR",
    os.path.join(os.path.dirname(EVENTS_DIR.rstrip("/")), "calls"))
CALLS_CAP = 16
CALLS_TTL_S = 1800
_CLEAR_ON = ("SessionStart", "SessionEnd")
_CLOSE_ON = ("PostToolUse", "PostToolUseFailure", "PermissionDenied")
_LOCK_WAIT_S = 0.2


def _mark_lossy(name, now):
    """Open calls were LOST (evicted by the cap, a corrupt map, a clear while some were open): a
    menu on screen may belong to a call no longer listed, so a later call could look like its
    owner. The resolver (scripts/menu_instance.py) gives no instance while this marker is fresh."""
    with open(os.path.join(CALLS_DIR, name + ".lossy"), "w") as f:
        f.write(str(now))

STATE_MAP = {
    "UserPromptSubmit": "working",
    "PreToolUse": "working",
    "PostToolUse": "working",
    "PreCompact": "working",
    "Stop": "idle",
    "SessionStart": "idle",
    "SessionEnd": "stopped",
}


def _call_entry(data, now):
    """What a menu can be matched against. Only short, derived fields: never the full input."""
    tool = data.get("tool_name") or ""
    inp = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    e = {"tool": tool, "ts": now}
    if tool == "AskUserQuestion":
        qs = [q.get("question") for q in (inp.get("questions") or []) if isinstance(q, dict)]
        e["questions"] = [q[:300] for q in qs if isinstance(q, str)]
    fp = inp.get("file_path") or inp.get("notebook_path")
    if isinstance(fp, str) and fp:
        e["file"] = os.path.basename(fp)[:200]
    return e


def update_open_calls(pane, data, event, now=None):
    """Maintain the pane's open-call map under a per-pane lock (parallel tools fire concurrently)."""
    now = time.time() if now is None else now
    tid = data.get("tool_use_id")
    if event == "PreToolUse" and not tid:
        return
    if event != "PreToolUse" and event not in _CLOSE_ON and event not in _CLEAR_ON:
        return
    os.makedirs(CALLS_DIR, exist_ok=True)
    name = pane.lstrip("%")
    path = os.path.join(CALLS_DIR, name + ".json")
    with open(os.path.join(CALLS_DIR, name + ".lock"), "a") as lf:
        # Never block the agent on a lock some hung hook holds: give up on calls/ instead.
        deadline = time.monotonic() + _LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    _mark_lossy(name, now)  # this update is lost: a later call could look like its owner
                    return
                time.sleep(0.01)
        try:
            with open(path) as f:
                calls = json.load(f)
            if not isinstance(calls, dict):
                raise ValueError("not a map")
        except FileNotFoundError:
            calls = {}
        except (OSError, ValueError):
            calls = {}
            _mark_lossy(name, now)
        if event in _CLEAR_ON:
            if not calls:
                return
            if event == "SessionStart" and data.get("source") != "startup":
                # compact / clear: the same process goes on, and so do its background subagents'
                # calls (resume too: not proven otherwise). Only a fresh startup has none to lose.
                _mark_lossy(name, now)
            calls = {}
        elif event == "PreToolUse":
            calls[tid] = _call_entry(data, now)
        elif tid in calls:
            del calls[tid]
        else:
            return
        kept = {k: v for k, v in calls.items()
                if isinstance(v, dict) and now - (v.get("ts") or 0) < CALLS_TTL_S}
        if len(kept) < len(calls):
            _mark_lossy(name, now)          # an old entry may still be open (a prompt left waiting)
        calls = kept
        if len(calls) > CALLS_CAP:
            calls = dict(sorted(calls.items(), key=lambda kv: kv[1].get("ts") or 0)[-CALLS_CAP:])
            _mark_lossy(name, now)
        fd, tmp = tempfile.mkstemp(dir=CALLS_DIR, suffix=".tmp")
        try:
            try:
                os.write(fd, json.dumps(calls).encode())
            finally:
                os.close(fd)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def _pane_lock(path):
    """A per-pane lock for the state file, taken with a short wait: (file, held). Never blocks the agent."""
    lf = open(path + ".lock", "a")
    deadline = time.monotonic() + _LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lf, True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return lf, False
            time.sleep(0.01)


def _read_pane(path):
    try:
        with open(path) as f:
            rec = json.load(f)
        return rec if isinstance(rec, dict) else None
    except (OSError, ValueError):
        return None


def _write_pane(path, out):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        os.write(fd, json.dumps(out).encode())
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _end_dialog(path):
    """A subagent's tool event: if the pane holds a dialog's waiting record, put back what it replaced."""
    lf, held = _pane_lock(path)
    try:
        if not held:
            return                          # a parent write is in flight: its state stands
        cur = _read_pane(path)
        if not cur or cur.get("state") != "waiting_permission" or "prev" not in cur:
            return
        prev = cur.get("prev")
        if isinstance(prev, dict) and prev.get("state"):
            _write_pane(path, prev)         # its own ts: the replaced state ages as it would have
        else:
            os.unlink(path)                 # nothing was there before the dialog
    finally:
        lf.close()


def main() -> None:
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        return
    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}
    event = data.get("hook_event_name") or ""
    try:
        update_open_calls(pane, data, event)
    except Exception:
        # The update is lost (a full disk, a permission error): mark the pane so a later call can
        # never look like the owner of this one's menu. The state file below must still be written.
        try:
            _mark_lossy(pane.lstrip("%"), time.time())
        except Exception:
            pass

    if data.get("agent_id"):
        # A subagent's event never writes the parent's turn state (docstring SUBAGENTS); its tool call
        # only ends a dialog's waiting record.
        if event == "PreToolUse" or event in _CLOSE_ON:
            os.makedirs(EVENTS_DIR, exist_ok=True)
            _end_dialog(os.path.join(EVENTS_DIR, pane.lstrip("%") + ".json"))
        return

    if event == "Notification":
        msg = (data.get("message") or "").lower()
        # ONLY permission/approval notifications imply a blocking dialog.
        # "Claude is waiting for your input" fires on plain idle (verified live
        # 2026-08-09 — mapping it to waiting_permission false-flagged an idle
        # session); Stop already covers idle, so ignore everything else.
        if "permission" in msg or "approv" in msg:
            state = "waiting_permission"
        else:
            return
    else:
        state = STATE_MAP.get(event)
        if not state:
            return

    out = {
        "pane": pane,
        "session_id": data.get("session_id"),
        "cwd": data.get("cwd"),
        # The CLI's own transcript location. cwd is where the hook FIRED, and it follows every
        # `cd`; the transcript lives under the directory the session STARTED in. Measured
        # 2026-10-07: 3 of 31 fresh seats had cd'd away, so a path rebuilt from cwd missed.
        "transcript_path": data.get("transcript_path"),
        "event": event,
        "tool": data.get("tool_name") or "",
        "ts": time.time(),
        "state": state,
    }
    os.makedirs(EVENTS_DIR, exist_ok=True)
    path = os.path.join(EVENTS_DIR, pane.lstrip("%") + ".json")
    lf, _held = _pane_lock(path)            # best effort: the parent's state is written either way
    try:
        if state == "waiting_permission":
            cur = _read_pane(path)
            if cur and cur.get("state") == "waiting_permission" and "prev" in cur:
                cur = cur.get("prev")       # a second notice: keep what the first one replaced
            out["prev"] = cur if isinstance(cur, dict) else None
        _write_pane(path, out)
    finally:
        lf.close()

    if event == "PostToolUse":
        react_hint(data)


def react_hint(data, out=None) -> None:
    """The seat's own reaction on the operator's message, told once (hooks/react_hint.py). Prints nothing otherwise."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import react_hint as RH
        text = RH.run(_DATA, data.get("session_id"))
        if text:
            (out or sys.stdout).write(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PostToolUse", "additionalContext": text}}))
    except Exception:  # noqa: BLE001 — the state file above is this hook's job; the hint is best-effort
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
