"""A subagent's tool calls never set the parent's turn state (gm msg_2c8dc461, 2026-12-31).

After gm's Stop, its background subagent's PreToolUse rewrote gm's ONE pane event to working/Bash and
agent-status reported "Active turn (Bash)" on an idle seat; iOS then folded the final reply into the live
steps group. The CLI tags a subagent's hook events with agent_id (+ agent_type): the payloads below are the
real shapes captured from the CLI 2.1.284 in a lab session (a background general-purpose subagent), the
paths shortened.
"""
import importlib.util
import json
import os
import subprocess
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(os.path.dirname(_HERE), "hooks", "state-event-hook.py")
SID = "sess-abc"
CWD = "/home/user/repos/demo"
AGENT = {"agent_id": "sub-agent-a", "agent_type": "general-purpose"}


def _base(event, **kw):
    d = {"session_id": SID, "cwd": CWD, "permission_mode": "default",
         "transcript_path": "/home/user/.claude/projects/-home-user-repos-demo/sess-abc.jsonl",
         "hook_event_name": event}
    d.update(kw)
    return d


def _tool(event, tid, tool="Bash", sub=False, **inp):
    d = _base(event, tool_name=tool, tool_use_id=tid, tool_input=inp)
    if sub:
        d.update(AGENT)
    return d


STOP_WITH_BACKGROUND = _base("Stop", stop_hook_active=False, last_assistant_message="Waiting for it.",
                             background_tasks=[{"id": AGENT["agent_id"], "type": "subagent",
                                                "status": "running", "agent_type": "general-purpose"}])


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    ev = tmp_path / "agent-events" / "panes"
    monkeypatch.setenv("ORCH_EVENTS_DIR", str(ev))
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("ORCH_CALLS_DIR", raising=False)
    return ev, tmp_path / "agent-events" / "calls"


def _fire(payload, pane="%9"):
    r = subprocess.run([sys.executable, HOOK], input=json.dumps(payload), capture_output=True,
                       text=True, env={**os.environ, "TMUX_PANE": pane}, timeout=10)
    assert r.returncode == 0 and r.stdout == ""          # HARD CONTRACT: exit 0, silent
    return r


def _pane(ev, pane="%9"):
    return json.loads((ev / (pane.lstrip("%") + ".json")).read_text())


def _calls(calls_dir, pane="%9"):
    try:
        return json.loads((calls_dir / (pane.lstrip("%") + ".json")).read_text())
    except FileNotFoundError:
        return {}


def _the_incident(ev):
    """gm's sequence: a turn launches a background subagent, the parent Stops, the subagent runs Bash."""
    _fire(_base("UserPromptSubmit", prompt="look into it"))
    _fire(_tool("PreToolUse", "toolu_AGENT", "Agent", description="dig", run_in_background=True))
    _fire(_tool("PostToolUse", "toolu_AGENT", "Agent"))
    _fire(STOP_WITH_BACKGROUND)
    assert _pane(ev)["state"] == "idle"
    _fire(_tool("PreToolUse", "toolu_CHILD", sub=True, command="echo child"))


def test_a_background_subagents_tool_call_after_the_parents_Stop_leaves_the_pane_idle(dirs):
    ev, _ = dirs
    _the_incident(ev)
    p = _pane(ev)
    assert (p["state"], p["event"]) == ("idle", "Stop"), p
    _fire(_tool("PostToolUse", "toolu_CHILD", sub=True))
    _fire(_base("SubagentStop", **AGENT))
    assert _pane(ev)["event"] == "Stop"


def test_CONTROL_the_main_agents_own_tool_call_still_marks_the_turn_working(dirs):
    # A Stop hook that blocks (the queue drain) continues the SAME turn with no UserPromptSubmit:
    # the parent's next tool call must still read working. Only agent_id decides, never "after a Stop".
    ev, _ = dirs
    _fire(STOP_WITH_BACKGROUND)
    _fire(_tool("PreToolUse", "toolu_MAIN", command="echo parent"))
    p = _pane(ev)
    assert (p["state"], p["event"], p["tool"]) == ("working", "PreToolUse", "Bash")


def test_a_subagents_call_still_feeds_the_open_call_map(dirs):
    # Its menu (an AskUserQuestion raised by the subagent) needs its instance: the map keeps it.
    ev, calls = dirs
    _fire(STOP_WITH_BACKGROUND)
    _fire(_tool("PreToolUse", "toolu_SUBAUQ", "AskUserQuestion", sub=True,
                questions=[{"question": "Which one?", "options": []}]))
    assert _calls(calls)["toolu_SUBAUQ"]["questions"] == ["Which one?"]
    _fire(_tool("PostToolUse", "toolu_SUBAUQ", "AskUserQuestion", sub=True))
    assert _calls(calls) == {}
    assert _pane(ev)["event"] == "Stop"


# The real notice for a SUBAGENT's dialog (lab, 2.1.284): it carries no agent_id; neither agent is named.
PERMISSION = _base("Notification", message="Claude needs your permission", notification_type="permission_prompt")


def test_a_subagents_permission_dialog_still_marks_the_pane_waiting(dirs):
    # The dialog is on the parent's screen and blocks it: that IS the pane's state.
    ev, _ = dirs
    _fire(STOP_WITH_BACKGROUND)
    _fire(_tool("PreToolUse", "toolu_CHILD", sub=True, command="touch probe"))
    _fire(PERMISSION)
    assert _pane(ev)["state"] == "waiting_permission"


@pytest.mark.parametrize("ends", ["PostToolUse", "PostToolUseFailure", "PermissionDenied", "PreToolUse"])
def test_the_subagents_next_call_after_the_dialog_puts_the_parents_state_back(dirs, ends):
    # Review r1/r2 on #1003: every later subagent event is skipped, so nothing cleared the waiting record and
    # the seat read "Waiting for permission approval" for HOOK_WAITING_TTL_S (900 s) after the answer. Measured:
    # Yes -> the subagent's PostToolUse for that call; its next call is a PreToolUse.
    ev, _ = dirs
    _fire(STOP_WITH_BACKGROUND)
    stop = _pane(ev)
    _fire(_tool("PreToolUse", "toolu_CHILD", sub=True, command="touch probe"))
    _fire(PERMISSION)
    _fire(PERMISSION)                       # a second notice keeps what the first one replaced
    _fire(_tool(ends, "toolu_CHILD" if ends != "PreToolUse" else "toolu_NEXT", sub=True))
    assert _pane(ev) == stop                 # the Stop record itself, its own ts included


@pytest.mark.parametrize("first", ["A", "B"])
def test_two_subagents_dialogs_end_on_the_Stop_whichever_is_answered_first(dirs, first):
    # Review r2/r3: the notices name no agent, so the record has no owner; either answer puts the Stop back and
    # never leaves a waiting record behind. A dialog still on screen is the screen's to show (docstring).
    ev, _ = dirs
    _fire(STOP_WITH_BACKGROUND)
    stop = _pane(ev)
    a = _tool("PreToolUse", "toolu_A", sub=True)
    b = dict(_tool("PreToolUse", "toolu_B", sub=True), agent_id="sub-agent-b")
    _fire(a)
    _fire(b)
    _fire(PERMISSION)                       # A's dialog
    _fire(PERMISSION)                       # B's dialog
    for who in ([a, b] if first == "A" else [b, a]):
        _fire(dict(who, hook_event_name="PostToolUse"))
        assert _pane(ev) == stop


def test_a_No_ends_through_the_parents_own_next_event(dirs):
    # Measured: after "No" the subagent fired only SubagentStop (it never writes the pane), then the parent woke on the
    # finished job's <task-notification> and Stopped. The parent's events overwrite the waiting record.
    ev, _ = dirs
    _fire(STOP_WITH_BACKGROUND)
    _fire(_tool("PreToolUse", "toolu_CHILD", sub=True, command="touch probe"))
    _fire(PERMISSION)
    _fire(_base("UserPromptSubmit", prompt="<task-notification>\n<task-id>a1</task-id>\n</task-notification>"))
    assert _pane(ev)["state"] == "working"
    _fire(_base("Stop", stop_hook_active=False, background_tasks=[]))
    p = _pane(ev)
    assert (p["state"], p["event"]) == ("idle", "Stop") and "prev" not in p


def test_a_parent_event_during_the_dialog_wins(dirs):
    ev, _ = dirs
    _fire(STOP_WITH_BACKGROUND)
    _fire(PERMISSION)
    _fire(_base("UserPromptSubmit", prompt="next"))
    _fire(_tool("PostToolUse", "toolu_CHILD", sub=True))
    p = _pane(ev)
    assert (p["state"], p["event"]) == ("working", "UserPromptSubmit")


def test_a_dialog_on_a_pane_with_no_record_leaves_no_record_after(dirs):
    ev, _ = dirs
    _fire(PERMISSION)
    assert _pane(ev)["state"] == "waiting_permission"
    _fire(_tool("PostToolUse", "toolu_CHILD", sub=True))
    assert not (ev / "9.json").exists()


def test_a_waiting_record_without_prev_is_left_alone(dirs):
    # A record an older hook wrote has no `prev`: there is nothing known to put back, so it is not touched.
    ev, _ = dirs
    ev.mkdir(parents=True, exist_ok=True)
    old = {"pane": "%9", "event": "Notification", "state": "waiting_permission", "ts": 1.0, "tool": ""}
    (ev / "9.json").write_text(json.dumps(old))
    _fire(_tool("PostToolUse", "toolu_CHILD", sub=True))
    assert _pane(ev) == old


def test_a_subagents_PostToolUse_never_takes_the_main_agents_react_hint(dirs, tmp_path):
    # The hint is told ONCE: a subagent that took it would leave the main agent's reply to repeat the emoji.
    import time
    last = tmp_path / "data" / "state" / "react-decider" / "last"
    last.mkdir(parents=True)
    (last / f"{SID}.json").write_text(json.dumps({
        "agent": "gm", "ref": "m1", "emoji": "\U0001F44D",
        "at": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())}))
    r = subprocess.run([sys.executable, HOOK], input=json.dumps(_tool("PostToolUse", "t1", sub=True)),
                       capture_output=True, text=True, env={**os.environ, "TMUX_PANE": "%9"}, timeout=10)
    assert r.returncode == 0 and r.stdout == ""
    assert not (last / f"{SID}.hinted").exists()
    r = subprocess.run([sys.executable, HOOK], input=json.dumps(_tool("PostToolUse", "t2")),
                       capture_output=True, text=True, env={**os.environ, "TMUX_PANE": "%9"}, timeout=10)
    assert "additionalContext" in r.stdout              # the main agent still gets it


# ---- end to end through the real detector ----------------------------------------------------

@pytest.fixture(scope="module")
def A():
    spec = importlib.util.spec_from_file_location("agent_status_sub", os.path.join(_HERE, "agent-status.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _idle_screen():
    with open(os.path.join(_HERE, "fixtures", "esc-auq", "post_esc_idle_v2.1.284.ansi"), encoding="utf-8") as f:
        return f.read()


def test_END_TO_END_agent_status_reads_IDLE_not_Active_turn(A, dirs, monkeypatch, tmp_path):
    ev, _ = dirs
    _the_incident(ev)
    home = tmp_path / "home"
    proj = home / ".claude" / "projects" / A._project_slug(CWD)
    proj.mkdir(parents=True)
    (proj / f"{SID}.jsonl").write_text("\n".join(json.dumps(e) for e in [
        {"type": "user", "message": {"content": [{"type": "text", "text": "look into it"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Waiting for it."}]}},
    ]) + "\n")
    monkeypatch.setattr(A, "check_claude_process", lambda s: {"running": True, "cpu": 1.0, "pid": 1234,
                                                              "rss_mb": 100, "elapsed": "01:00"})
    monkeypatch.setattr(A, "get_tmux_output", lambda s, *a, **k: _idle_screen())
    monkeypatch.setattr(A, "EVENTS_DIR", str(ev))
    monkeypatch.setattr(A, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(A, "get_pane_id", lambda s: "%9")
    monkeypatch.setattr(os.path, "expanduser", lambda p: str(home) if p == "~" else p)
    # Sealed from the host (review r1): no live deriver row, headless marker or real seat name is read.
    monkeypatch.setattr(A, "_headless_seat", lambda s: None)
    monkeypatch.setattr(A, "ORCH_DIR", str(tmp_path / "data"))
    st = A.get_agent_status("test-subagent-seat", deriver=False)
    assert st["state"] == "idle", st
    assert "Active turn" not in (st["activity"] or "")


def _status_over(A, monkeypatch, tmp_path, ev, record):
    """agent-status over a pane record written by hand: an idle screen, a turn-ended transcript, sealed from the host."""
    ev.mkdir(parents=True, exist_ok=True)
    (ev / "9.json").write_text(json.dumps(record))
    home = tmp_path / "home"
    proj = home / ".claude" / "projects" / A._project_slug(CWD)
    proj.mkdir(parents=True, exist_ok=True)
    (proj / f"{SID}.jsonl").write_text(json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Waiting for it."}]}}) + "\n")
    monkeypatch.setattr(A, "check_claude_process", lambda s: {"running": True, "cpu": 1.0, "pid": 1234,
                                                              "rss_mb": 100, "elapsed": "01:00"})
    monkeypatch.setattr(A, "get_tmux_output", lambda s, *a, **k: _idle_screen())
    monkeypatch.setattr(A, "EVENTS_DIR", str(ev))
    monkeypatch.setattr(A, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(A, "get_pane_id", lambda s: "%9")
    monkeypatch.setattr(os.path, "expanduser", lambda p: str(home) if p == "~" else p)
    monkeypatch.setattr(A, "_headless_seat", lambda s: None)
    monkeypatch.setattr(A, "ORCH_DIR", str(tmp_path / "data"))
    return A.get_agent_status("test-subagent-seat", deriver=False)


def _child_record(**kw):
    """What a hook that still records a child's call in the pane file writes (the fleet's attributing fork)."""
    import time
    rec = {"pane": "%9", "session_id": SID, "cwd": CWD, "event": "PreToolUse", "tool": "Bash",
           "ts": time.time(), "state": "working", "agent_id": AGENT["agent_id"]}
    rec.update(kw)
    return rec


def test_READER_a_childs_working_record_never_asserts_the_seats_turn(A, dirs, monkeypatch, tmp_path):
    ev, _ = dirs
    st = _status_over(A, monkeypatch, tmp_path, ev, _child_record())
    assert st["state"] == "idle", st
    assert "Active turn" not in (st["activity"] or "")


def test_READER_CONTROL_the_seats_own_working_record_still_does(A, dirs, monkeypatch, tmp_path):
    ev, _ = dirs
    st = _status_over(A, monkeypatch, tmp_path, ev, _child_record(agent_id=None))
    assert st["state"] == "working" and st["confidence"] == "hook", st
