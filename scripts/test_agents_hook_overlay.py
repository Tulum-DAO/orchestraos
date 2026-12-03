"""/agents lays each seat's NEWEST hook event over the sweep it serves (recording 12-03 10:21, gm msg_2b8e4a45).

/agents is stale-while-revalidate: a new hook event starts a ~6 s fleet sweep but the request that noticed it,
and every one until the sweep lands, got the OLD rows. gm's turn had ended (idle), Shaw's message landed
(UserPromptSubmit -> working), and /agents still said idle, so the rail dropped gm out of WORKING for 2.5 s.
Now an event written after a row's own read (state_read_at) wins: working on a prompt or a tool, idle on Stop.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import watch_gateway as wg  # noqa: E402
from test_gateway_scopes import _FakeRequest, _run  # noqa: E402


def _row(state, read_at, **kw):
    r = {"id": "gm", "tmux_session": "gm", "state": state, "activity": "swept", "tool": "",
         "confidence": "screen", "state_read_at": read_at, "state_age_s": 40,
         "chip": {"name": "gm", "kind": "claude", "status": "idle" if state == "idle" else "needs_you"}}
    r.update(kw)
    return r


def _ev(state, ts, tool=""):
    return {"state": state, "ts": ts, "tool": tool, "event": "x"}


def test_a_prompt_after_the_read_serves_working_not_the_stale_idle():
    rows = [_row("idle", 100.0)]
    out = wg.overlay_hook_events(rows, lambda s, after: _ev("working", 102.0), {}, now=102.5)
    o = out[0]
    assert o["state"] == "working" and o["state_source"] == "hook" and o["confidence"] == "hook"
    assert o["activity"] == "Active turn" and o["state_age_s"] == 0
    assert o["chip"]["status"] == "working"
    assert rows[0]["state"] == "idle", "the cached sweep row is never changed in place"


def test_a_stop_after_the_read_serves_idle():
    rows = [_row("working", 100.0)]
    o = wg.overlay_hook_events(rows, lambda s, after: _ev("idle", 101.0), {}, now=103.0)[0]
    assert o["state"] == "idle" and o["chip"]["status"] == "idle"


def test_no_hook_event_takes_down_a_menu_the_sweep_read():
    """grok-gm on 104d9b94: another PreToolUse (or PreCompact) can fire while a permission dialog is still up.
    Claude review on 18802c12: an idle event is no proof either. SessionStart maps to idle too, and the hook file is
    per pane, so a child `claude -p` in the same pane can write Stop or SessionStart while the seat's question is up.
    Only the next sweep, which reads the screen, takes a menu down."""
    for row in (_row("waiting", 100.0, has_pending_menu=True), _row("waiting", 100.0),
                _row("working", 100.0, has_pending_menu=True)):
        for ev in (_ev("working", 101.0, "Bash"), _ev("idle", 101.0)):
            out = wg.overlay_hook_events([row], lambda s, after, ev=ev: ev, {}, now=101.0)
            assert out[0] is row


def test_a_tool_call_on_a_stalled_seat_serves_working_with_its_tool():
    rows = [_row("stalled", 100.0)]
    o = wg.overlay_hook_events(rows, lambda s, after: _ev("working", 101.0, "Bash"), {}, now=101.0)[0]
    assert o["state"] == "working" and o["tool"] == "Bash" and o["activity"] == "Active turn (Bash)"


def test_an_event_from_before_the_read_is_already_in_the_row():
    rows = [_row("waiting", 100.0, has_pending_menu=True)]
    out = wg.overlay_hook_events(rows, lambda s, after: _ev("working", 99.0), {}, now=101.0)
    assert out[0] is rows[0]


def test_agreeing_with_the_sweep_keeps_its_activity():
    rows = [_row("working", 100.0, activity="Running tests (Bash)")]
    out = wg.overlay_hook_events(rows, lambda s, after: _ev("working", 101.0, "Bash"), {}, now=101.0)
    assert out[0] is rows[0]


def test_only_working_and_idle_are_taken_over():
    for st in ("waiting_permission", "stopped", None):
        rows = [_row("idle", 100.0)]
        assert wg.overlay_hook_events(rows, lambda s, after: _ev(st, 101.0), {}, now=101.0)[0] is rows[0]


def test_rows_with_no_read_or_no_session_are_served_as_swept():
    offline = {"id": "x", "tmux_session": "x", "state": "offline", "state_read_at": None}
    old = {"id": "y", "tmux_session": "y", "state": "idle", "confidence": "screen"}   # a sweep before this field
    rows = [offline, old]
    out = wg.overlay_hook_events(rows, lambda s, after: _ev("working", 1e12), {}, now=1e12)
    assert out[0] is offline and out[1] is old


def test_pending_cards_keep_the_chip_at_needs_you():
    rows = [_row("idle", 100.0)]
    o = wg.overlay_hook_events(rows, lambda s, after: _ev("working", 101.0), {"gm": 2}, now=101.0)[0]
    assert o["state"] == "working" and o["chip"]["status"] == "needs_you"


def test_a_broken_reader_never_breaks_the_list():
    rows = [_row("idle", 100.0)]
    def boom(s, after):
        raise OSError("gone")
    assert wg.overlay_hook_events(rows, boom, {}, now=101.0)[0] is rows[0]


# ---- end to end: the real sweep, then /agents 2 s after a hook event ----

def _sweep(tmp_path, monkeypatch, state, event):
    panes = tmp_path / "orch" / "state" / "agent-events" / "panes"
    panes.mkdir(parents=True)
    (panes / "7.json").write_text(json.dumps(event))

    class _AS:
        def get_pane_id(self, sess):
            return "%7"

        def get_agent_status(self, sess):
            return {"state": state, "activity": "At the prompt", "confidence": "screen+hook",
                    "process": {"runtime": "claude", "cpu": 0.1, "pid": os.getpid()}}

    monkeypatch.setattr(wg, "ORCH_DIR", tmp_path / "orch")
    monkeypatch.setattr(wg, "_agent_status", lambda: _AS())
    monkeypatch.setattr(wg, "_tmux_session_names", lambda: ["gm"])
    monkeypatch.setattr(wg, "_live_voice_call", lambda: None)
    rows = wg.compute_agents()
    # The cache as the background sweep left it; no refresh may start in this test.
    monkeypatch.setattr(wg, "_agents_cache", {"data": rows, "at": time.time(), "reg_mtime": None,
                                              "event_mtime": None, "refreshing": True})
    monkeypatch.setattr(wg, "_registry_mtime", lambda: None)
    monkeypatch.setattr(wg, "_newest_event_mtime", lambda: None)
    monkeypatch.setattr(wg, "_may_see_usage", lambda req: False)
    return panes / "7.json"


def _agents(monkeypatch):
    monkeypatch.setattr(wg, "_authorized", lambda req: True)
    req = _FakeRequest("GET", "/agents")
    return {r["tmux_session"]: r for r in json.loads(_run(wg.handle_agents(req)).body)["agents"]}


def test_agents_2s_after_a_prompt_says_working_not_the_swept_idle(tmp_path, monkeypatch):
    """gm's red case: the sweep read an idle seat; Shaw's message lands; /agents asked 2 s later."""
    now = time.time()
    ev = _sweep(tmp_path, monkeypatch, "idle", {"state": "idle", "event": "Stop", "ts": now - 15})
    swept = wg._agents_cache["data"][0]
    assert swept["state"] == "idle" and isinstance(swept["state_read_at"], float)
    time.sleep(0.02)
    ev.write_text(json.dumps({"state": "working", "event": "UserPromptSubmit", "tool": "", "ts": time.time()}))
    row = _agents(monkeypatch)["gm"]
    assert row["state"] == "working", "a stale idle was served after the seat's prompt"
    assert row["state_source"] == "hook" and row["chip"]["status"] == "working"
    assert wg._agents_cache["data"][0]["state"] == "idle", "the cache still holds the sweep"


def test_agents_with_no_newer_event_serves_the_sweep(tmp_path, monkeypatch):
    now = time.time()
    _sweep(tmp_path, monkeypatch, "idle", {"state": "idle", "event": "Stop", "ts": now - 15})
    row = _agents(monkeypatch)["gm"]
    assert row["state"] == "idle" and "state_source" not in row
