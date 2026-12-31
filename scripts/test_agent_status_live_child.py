"""A seat blocked on a live subagent is 'working' (waiting on child), never 'stalled' (gm msg_d0b7b58b item 3).

Ported from the fleet's reader with its tests (gm msg_ea0329ae): since #1003 a child's calls no longer refresh the
pane hook file, so before this a parent inside its Agent call (a frozen screen for as long as its helper works, 53 min
measured) read 'stalled' after STALL_S and fed death:wedged. The agents.json cases cover a hook that writes one (the
fleet's attributing fork); the transcript cases cover every install.
"""
import hashlib
import importlib.util
import json
import os
import time

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("agent_status_live_child", os.path.join(_HERE, "agent-status.py"))
A = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(A)

RULE = "\u2500" * 40
STATUS_BAR = ("  \u2b06 /gsd:update \u2502 \033[2mclaude-fable-5[1m]\033[0m \u2502 demo\n"
              "  \u23f5\u23f5 bypass permissions on (shift+tab to cycle)")


def pane(output="", spinner="", composer="", status=STATUS_BAR):
    parts = [p for p in (output, spinner) if p]
    parts += [RULE, f"\u276f\xa0{composer}", RULE, status]
    return "\n".join(parts) + "\n"


@pytest.fixture
def iso(tmp_path, monkeypatch):
    """Sealed from the host: state, events and data dir in tmp; no live deriver, headless or model-switch read."""
    monkeypatch.setattr(A, "STATE_DIR", str(tmp_path / "st"))
    monkeypatch.setattr(A, "EVENTS_DIR", str(tmp_path / "ev"))
    monkeypatch.setattr(A, "ORCH_DIR", str(tmp_path / "data"))
    os.makedirs(tmp_path / "ev", exist_ok=True)
    monkeypatch.setattr(A, "check_claude_process", lambda s: {
        "running": True, "pid": 1, "cpu": 1.0, "rss_mb": 100, "elapsed": "01:00", "children": 0})
    monkeypatch.setattr(A, "get_pane_id", lambda s: "%7")
    monkeypatch.setattr(A, "_headless_seat", lambda s: None)
    real = A.get_agent_status
    monkeypatch.setattr(A, "get_agent_status", lambda s: real(s, deriver=False))
    return tmp_path



def _frozen(iso, monkeypatch, transcript=None):
    """Screen spinning but unchanged for STALL_S + 120 s, the pane hook file quiet for 700 s."""
    raw = pane(spinner="\u273b Churning\u2026 (esc to interrupt)")
    monkeypatch.setattr(A, "get_tmux_output", lambda s, lines=0: raw)
    ev = {"pane": "%7", "session_id": "sid", "event": "PreToolUse", "tool": "Agent",
          "ts": time.time() - 700, "state": "working", "transcript_path": transcript}
    (iso / "ev" / "7.json").write_text(json.dumps(ev))
    shash = hashlib.md5(A.strip_ansi(raw).encode()).hexdigest()
    os.makedirs(A.STATE_DIR, exist_ok=True)
    open(A._state_path("tgt"), "w").write(json.dumps({
        "state": "thinking", "since": time.time() - 3600,
        "screen_hash": shash, "hash_since": time.time() - A.STALL_S - 120}))


def _e(tool, age_s, event="PreToolUse", state="working", sid="sid", open_ages=None):
    """An agents.json entry as state-event-hook.update_agents writes it."""
    if open_ages is None:
        open_ages = [age_s] if event == "PreToolUse" else []
    return {"event": event, "tool": tool, "ts": time.time() - age_s, "state": state,
            "agent_type": "general-purpose", "session_id": sid,
            "open": {f"t{i}": time.time() - a for i, a in enumerate(open_ages)}}


def _agents(iso, entries):
    (iso / "ev" / "7.agents.json").write_text(json.dumps(entries))


def _transcript(iso, finished, age_s=30):
    t = iso / "proj" / "sid.jsonl"
    sub = iso / "proj" / "sid" / "subagents"
    sub.mkdir(parents=True)
    t.write_text("")
    rec = {"type": "assistant", "message": {"role": "assistant",
                                            "stop_reason": "end_turn" if finished else "tool_use",
                                            "content": [{"type": "text", "text": "x"}]}}
    f = sub / "agent-a22dc3cba842.jsonl"
    f.write_text(json.dumps(rec) + "\n")
    os.utime(f, (time.time() - age_s, time.time() - age_s))
    return str(t)


def test_a_child_tool_event_in_the_last_minute_means_waiting_not_stalled(iso, monkeypatch):
    _frozen(iso, monkeypatch)
    _agents(iso, {"main": _e("Agent", 700),
                  "a22dc3cba842c8e4a": _e("Bash", 20, event="PostToolUse")})
    r = A.get_agent_status("tgt")
    assert r["state"] == "working" and r["confidence"] == "subagent"
    assert r["waiting_on_child"]["agent_id"] == "a22dc3cba842c8e4a" and r["waiting_on_child"]["source"] == "hook"
    assert "Waiting on subagent" in r["activity"] and "(Bash)" in r["activity"]


def test_a_silently_thinking_child_still_counts_by_its_transcript(iso, monkeypatch):
    _frozen(iso, monkeypatch, transcript=_transcript(iso, finished=False, age_s=A.CHILD_TRANSCRIPT_S - 60))
    r = A.get_agent_status("tgt")
    assert r["state"] == "working" and r["waiting_on_child"]["source"] == "transcript"


def test_no_live_child_still_stalls(iso, monkeypatch):
    """Opposite direction: a finished child, a stale hook child, or the seat's own 'main' entry
    never hold off 'stalled'."""
    _frozen(iso, monkeypatch, transcript=_transcript(iso, finished=True))
    _agents(iso, {"main": _e("Agent", 5),
                  "old": _e("Bash", A.CHILD_LIVE_S + 30, event="PostToolUse")})
    r = A.get_agent_status("tgt")
    assert r["state"] == "stalled" and "waiting_on_child" not in r


def test_r1_only_this_sessions_active_children_count(iso, monkeypatch):
    _frozen(iso, monkeypatch)
    _agents(iso, {"other": _e("Bash", 5, event="PostToolUse", sid="old-session"),
                  "done": _e("", 5, event="Stop", state="idle")})
    assert A.get_agent_status("tgt")["state"] == "stalled"


def test_r1_a_child_inside_a_long_tool_call_is_live(iso, monkeypatch):
    _frozen(iso, monkeypatch)
    _agents(iso, {"long": _e("Bash", 240, event="PreToolUse")})          # 4 min into one tool call
    r = A.get_agent_status("tgt")
    assert r["state"] == "working" and r["waiting_on_child"]["agent_id"] == "long"
    _agents(iso, {"long": _e("Bash", 240, event="PostToolUse")})         # its tool ended 4 min ago
    assert A.get_agent_status("tgt")["state"] == "stalled"


def test_r1_a_child_file_that_breaks_the_reader_never_breaks_status(iso, monkeypatch):
    import subagent_files
    _frozen(iso, monkeypatch, transcript=_transcript(iso, finished=False))
    monkeypatch.setattr(subagent_files, "subagent_finished",
                        lambda p: (_ for _ in ()).throw(TypeError("torn record")))
    assert A.get_agent_status("tgt")["state"] == "stalled"


def test_r2_a_long_call_survives_a_parallel_call_that_ends(iso, monkeypatch):
    _frozen(iso, monkeypatch)
    _agents(iso, {"c": _e("Read", 200, event="PostToolUse", open_ages=[250])})   # A open 250 s, B closed
    assert A.get_agent_status("tgt")["state"] == "working"


def test_g105_a_phantom_open_call_or_old_transcript_is_not_a_live_child(iso, monkeypatch):
    """gm msg_9a843d86: 11-04 pane %1182 held one ScheduleWakeup 'open' for 17 min with no subagent transcript
    and agent-status said waiting_on_child. gm msg_a44dff64 (12-31) widened the open-call window to 30 min (a
    child inside one long call) and accepted that cost; past CHILD_OPEN_TOOL_S / CHILD_TRANSCRIPT_S it is stalled."""
    _frozen(iso, monkeypatch, transcript=_transcript(iso, finished=False, age_s=A.CHILD_TRANSCRIPT_S + 30))
    _agents(iso, {"a035872e500a9dbb3": _e("ScheduleWakeup", A.CHILD_OPEN_TOOL_S + 60, event="PreToolUse")})
    assert A.get_agent_status("tgt")["state"] == "stalled"
    assert A.CHILD_OPEN_TOOL_S == 1800 and A.CHILD_TRANSCRIPT_S == 300 and A.CHILD_LIVE_S == 60


def test_g105_future_or_junk_stamps_are_never_live(iso, monkeypatch):
    _frozen(iso, monkeypatch)
    for bad in ({"fut": _e("Bash", -3600, event="PostToolUse")},                     # event an hour ahead
                {"futopen": _e("Bash", 900, event="PostToolUse", open_ages=[-3600])},  # open call an hour ahead
                {"inf": dict(_e("Bash", 5, event="PostToolUse"), ts=float("inf"))},
                {"junk": dict(_e("Bash", 5, event="PostToolUse"), ts="soon")}):
        _agents(iso, bad)
        assert A.get_agent_status("tgt")["state"] == "stalled", bad
    _agents(iso, {"junk": dict(_e("Bash", 5, event="PostToolUse"), ts="soon"), "ok": _e("Bash", 10)})
    assert A.get_agent_status("tgt")["waiting_on_child"]["agent_id"] == "ok"   # junk no longer hides the rest


def test_g105_a_transcript_dated_in_the_future_is_not_live(iso, monkeypatch):
    _frozen(iso, monkeypatch, transcript=_transcript(iso, finished=False, age_s=-3600))
    assert A.get_agent_status("tgt")["state"] == "stalled"


def test_r1_1005_an_agents_entry_never_counts_without_a_session_id(iso, monkeypatch):
    """A hook event and an agents.json entry that both lack session_id (an older hook) are not 'the same session'."""
    _frozen(iso, monkeypatch)
    ev = json.loads((iso / "ev" / "7.json").read_text())
    ev.pop("session_id")
    (iso / "ev" / "7.json").write_text(json.dumps(ev))
    entry = _e("Bash", 5, event="PostToolUse")
    entry.pop("session_id")
    _agents(iso, {"anon": entry})
    assert A.get_agent_status("tgt")["state"] == "stalled"


def test_r1_1005_the_freshest_live_transcript_is_the_one_reported(iso, monkeypatch):
    t = _transcript(iso, finished=False, age_s=200)
    sub = iso / "proj" / "sid" / "subagents"
    newer = sub / "agent-bbbbbbbbbbbb.jsonl"
    newer.write_text(next(sub.glob("agent-*.jsonl")).read_text())
    os.utime(newer, (time.time() - 20, time.time() - 20))
    real_scandir = os.scandir

    class _OldestFirst:                     # list the older live child first, whatever the filesystem order
        def __init__(self, path):
            self._it = real_scandir(path)
            self._items = sorted(self._it, key=lambda e: e.stat().st_mtime)
        def __enter__(self):
            return iter(self._items)
        def __exit__(self, *a):
            self._it.close()
    monkeypatch.setattr(A.os, "scandir", _OldestFirst)
    _frozen(iso, monkeypatch, transcript=t)
    r = A.get_agent_status("tgt")
    assert r["waiting_on_child"]["agent_id"] == "bbbbbbbbbbbb" and 0 <= r["waiting_on_child"]["age_s"] <= 25


def test_r1_1005_a_stamp_a_little_ahead_never_reports_a_negative_age(iso, monkeypatch):
    t = _transcript(iso, finished=False)
    f = next((iso / "proj" / "sid" / "subagents").glob("agent-*.jsonl"))
    os.utime(f, (time.time() + 3, time.time() + 3))       # within CHILD_FUTURE_SKEW_S: live, age 0
    _frozen(iso, monkeypatch, transcript=t)
    assert A.get_agent_status("tgt")["waiting_on_child"]["age_s"] == 0


# A child inside ONE long call (a suite queued on the heavy line) writes nothing until it returns (gm msg_a44dff64).
def _call_transcript(iso, records, age_s):
    t = iso / "proj" / "sid.jsonl"
    sub = iso / "proj" / "sid" / "subagents"
    sub.mkdir(parents=True)
    t.write_text("")
    f = sub / "agent-c0ffee000001.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in records))
    os.utime(f, (time.time() - age_s, time.time() - age_s))
    return str(t), str(f)


def _use(*ids):
    return {"type": "assistant", "message": {"role": "assistant", "stop_reason": "tool_use",
            "content": [{"type": "tool_use", "id": i, "name": "Bash", "input": {}} for i in ids]}}


def _result(i):
    return {"type": "user", "message": {"role": "user",
            "content": [{"type": "tool_result", "tool_use_id": i, "content": "ok"}]}}


ASK = {"type": "user", "message": {"role": "user", "content": "run the suite"}}


def test_long_call_a_child_12_min_into_one_call_is_live_by_its_open_call(iso, monkeypatch):
    _frozen(iso, monkeypatch)
    _agents(iso, {"suite": _e("Bash", 720, event="PreToolUse")})
    r = A.get_agent_status("tgt")
    assert r["state"] == "working" and r["waiting_on_child"]["agent_id"] == "suite"


def test_long_call_a_child_12_min_into_one_call_is_live_by_its_transcript(iso, monkeypatch):
    t, _ = _call_transcript(iso, [ASK, _use("u1"), _result("u1"), _use("u2")], age_s=720)
    _frozen(iso, monkeypatch, transcript=t)
    r = A.get_agent_status("tgt")
    assert r["state"] == "working" and r["waiting_on_child"]["source"] == "transcript"


def test_long_call_a_quiet_child_whose_calls_all_returned_is_not_live(iso, monkeypatch):
    t, _ = _call_transcript(iso, [ASK, _use("u1"), _result("u1")], age_s=720)
    _frozen(iso, monkeypatch, transcript=t)
    assert A.get_agent_status("tgt")["state"] == "stalled"


def test_long_call_an_open_call_past_the_window_is_not_live(iso, monkeypatch):
    t, _ = _call_transcript(iso, [ASK, _use("u1")], age_s=A.CHILD_OPEN_TOOL_S + 60)
    _frozen(iso, monkeypatch, transcript=t)
    _agents(iso, {"old": _e("Bash", A.CHILD_OPEN_TOOL_S + 60, event="PreToolUse")})
    assert A.get_agent_status("tgt")["state"] == "stalled"


def test_long_call_open_tool_call_reads_parallel_calls_and_final_answers(tmp_path):
    import subagent_files as SF

    def f(records):
        p = tmp_path / f"t{len(list(tmp_path.iterdir()))}.jsonl"
        p.write_text("".join(json.dumps(r) + "\n" for r in records))
        return str(p)
    assert SF.subagent_open_tool_call(f([ASK, _use("a", "b"), _result("a")])) is True       # b still running
    assert SF.subagent_open_tool_call(f([ASK, _use("a"), _use("b"), _result("b")])) is True  # a still running
    assert SF.subagent_open_tool_call(f([ASK, _use("a", "b"), _result("a"), _result("b")])) is False
    done = {"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "done"}]}}
    assert SF.subagent_open_tool_call(f([ASK, _use("a"), _result("a"), done])) is False
    assert SF.subagent_open_tool_call(f([ASK])) is False
    assert SF.subagent_open_tool_call(str(tmp_path / "missing.jsonl")) is False


def _call(i, input_bytes=40):
    """One tool_use block per assistant line, as the CLI writes it."""
    return {"type": "assistant", "message": {"role": "assistant", "stop_reason": "tool_use",
            "content": [{"type": "tool_use", "id": i, "name": "Bash", "input": {"command": "x" * input_bytes}}]}}


def _res(i, size=40):
    return {"type": "user", "message": {"role": "user",
            "content": [{"type": "tool_result", "tool_use_id": i, "content": "y" * size}]}}


ATTACH = {"type": "attachment", "attachment": {"type": "todo", "content": []}}


def test_review_1006_a_siblings_result_never_hides_an_open_call_further_back(tmp_path):
    """Fenced r1 on #1006: call a (still running), call b with a 20 KB input, b's 6 KB result. The last 8 KB holds
    only b's result; the reader must look further back and find a still open."""
    import subagent_files as SF
    p = tmp_path / "agent-x.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in
                         [ASK, _call("a"), ATTACH, _call("b", 20000), ATTACH, _res("b", 6000), ATTACH]))
    assert SF.subagent_open_tool_call(str(p)) is True
    p.write_text("".join(json.dumps(r) + "\n" for r in
                         [ASK, _call("a"), ATTACH, _call("b", 20000), ATTACH, _res("b", 6000), _res("a", 6000)]))
    assert SF.subagent_open_tool_call(str(p)) is False


def test_review_1006_malformed_call_records_never_break_or_open_a_child(tmp_path):
    import subagent_files as SF
    p = tmp_path / "agent-y.jsonl"
    no_id = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Bash"}]}}
    bad_res = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": ["x"]}]}}
    odd = {"type": "assistant", "message": "not a dict"}
    p.write_text("".join(json.dumps(r) + "\n" for r in [ASK, no_id, bad_res, odd]))
    assert SF.subagent_open_tool_call(str(p)) is False
    p.write_text("".join(json.dumps(r) + "\n" for r in [ASK, _call("ok"), bad_res, odd]))
    assert SF.subagent_open_tool_call(str(p)) is True          # a bad sibling record does not hide a real open call
