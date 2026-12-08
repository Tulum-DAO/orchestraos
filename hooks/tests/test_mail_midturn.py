"""Urgent mail reaches a WORKING seat at its next tool boundary (hooks/mail_midturn.py, called from state-event-hook.py
on PostToolUse). Before it, mail to a busy seat sat pending until the turn ended: on 2026-12-08 five high-priority
messages to the coordinator seat stayed undelivered while it worked, and the operator had to tell it one was waiting.

Judged on four words: instant (the next tool call surfaces it), traceable (delivered_at + surfaced_by + the body file),
idempotent (a row surfaces once, by this hook or by the router), robust (any error is no notice, never a failed hook).
"""
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
HOOKS = HERE.parent
sys.path.insert(0, str(HOOKS))
import mail_midturn as MM  # noqa: E402

SEAT = "planner-seat"
PANE = "%77"


def _data(tmp_path, agents=None):
    d = tmp_path / "data"
    (d / "state" / "agent-events" / "panes").mkdir(parents=True)
    (d / "registry.json").write_text(json.dumps({"agents": agents or {SEAT: {"name": SEAT, "tmux_session": SEAT}}}))
    c = sqlite3.connect(d / "state" / "tasks.db")
    c.execute("create table messages (id text primary key, from_agent text, to_agent text, type text, priority text, "
              "subject text, body text, status text, created_at text, delivered_at text, metadata text)")
    c.commit(); c.close()
    (tmp_path / "msgs").mkdir()
    return d


def _mail(d, mid, *, to=SEAT, frm="runner", priority="high", type="task", status="pending", subject="please look",
          body="the body", metadata=None, age_s=5):
    ts = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - age_s))
    c = sqlite3.connect(d / "state" / "tasks.db")
    c.execute("insert into messages values (?,?,?,?,?,?,?,?,?,?,?)",
              (mid, frm, to, type, priority, subject, body, status, ts, None, json.dumps(metadata or {})))
    c.commit(); c.close()


def _row(d, mid):
    c = sqlite3.connect(d / "state" / "tasks.db"); c.row_factory = sqlite3.Row
    r = dict(c.execute("select * from messages where id=?", (mid,)).fetchone()); c.close()
    return r


def _run(d, tmp_path, **kw):
    kw.setdefault("session_of", lambda pane: SEAT)
    return MM.run(str(d), PANE, tmp_dir=str(tmp_path / "msgs"), **kw)


def test_a_high_mail_surfaces_at_the_next_tool_call_and_turns_delivered(tmp_path):
    d = _data(tmp_path)
    _mail(d, "msg_a1", subject="Runday is trying to reach you", body="call back about the venue")
    text = _run(d, tmp_path)
    path = tmp_path / "msgs" / "agent-msg-msg_a1.md"
    assert f"[MAIL from runner | high] Runday is trying to reach you - read {path}" in text
    r = _row(d, "msg_a1")
    assert r["status"] == "delivered" and r["delivered_at"]
    assert json.loads(r["metadata"])["surfaced_by"] == f"midturn-hook:{SEAT}"
    assert "call back about the venue" in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_the_same_mail_never_surfaces_twice(tmp_path):
    d = _data(tmp_path)
    _mail(d, "msg_a1")
    assert _run(d, tmp_path)
    assert _run(d, tmp_path) is None
    assert _run(d, tmp_path) is None


def test_mail_the_router_already_delivered_is_left_alone(tmp_path):
    d = _data(tmp_path)
    _mail(d, "msg_a1", status="delivered")
    assert _run(d, tmp_path) is None


def test_a_row_won_by_the_router_between_read_and_claim_gives_no_notice(tmp_path, monkeypatch):
    d = _data(tmp_path)
    _mail(d, "msg_a1")
    real = MM.pending_urgent

    def read_then_router_delivers(*a, **k):
        rows = real(*a, **k)
        c = sqlite3.connect(d / "state" / "tasks.db")
        c.execute("update messages set status='delivered' where id='msg_a1'"); c.commit(); c.close()
        return rows
    monkeypatch.setattr(MM, "pending_urgent", read_then_router_delivers)
    assert _run(d, tmp_path) is None
    assert "surfaced_by" not in json.loads(_row(d, "msg_a1")["metadata"] or "{}")


def test_medium_mail_waits_for_the_boundary_unless_its_sender_is_urgent_for_this_seat(tmp_path):
    d = _data(tmp_path)
    _mail(d, "msg_m1", frm="friday", priority="medium")
    assert _run(d, tmp_path) is None and _row(d, "msg_m1")["status"] == "pending"
    (d / "state" / "midturn-mail.json").write_text(json.dumps({"urgent_from": {SEAT: ["friday"], "other": ["x"]}}))
    assert "[MAIL from friday | medium]" in _run(d, tmp_path)


@pytest.mark.parametrize("type_", ["held_message", "approval_resolved", "questionnaire_submitted", "promote_notice",
                                   "lineage_hydrate", "lineage_soft_handoff"])
def test_lanes_with_their_own_delivery_are_left_alone(tmp_path, type_):
    d = _data(tmp_path)
    _mail(d, "msg_x", type=type_, priority="critical")
    assert _run(d, tmp_path) is None and _row(d, "msg_x")["status"] == "pending"


def test_mail_for_another_seat_is_not_this_seats(tmp_path):
    d = _data(tmp_path, agents={SEAT: {"tmux_session": SEAT}, "other": {"tmux_session": "other"}})
    _mail(d, "msg_o", to="other")
    assert _run(d, tmp_path) is None


def test_mail_to_a_retired_alias_of_this_seat_surfaces(tmp_path):
    d = _data(tmp_path, agents={"planner-g1": {"succeeded_by": SEAT}, SEAT: {"tmux_session": SEAT}})
    _mail(d, "msg_r", to="planner-g1")
    assert "msg_r" in _run(d, tmp_path)


def test_at_most_five_per_tool_call_oldest_first_the_rest_next_call(tmp_path):
    d = _data(tmp_path)
    for i in range(7):
        _mail(d, f"msg_{i}", age_s=100 - i)
    first = _run(d, tmp_path)
    assert [f"msg_{i}" in first for i in range(7)] == [True] * 5 + [False] * 2
    assert "msg_5" in _run(d, tmp_path)


def test_switched_off_by_config(tmp_path):
    d = _data(tmp_path)
    _mail(d, "msg_a1")
    (d / "state" / "midturn-mail.json").write_text(json.dumps({"enabled": False}))
    assert _run(d, tmp_path) is None and _row(d, "msg_a1")["status"] == "pending"


@pytest.mark.parametrize("breakage", ["no-db", "no-session", "bad-config", "no-pane"])
def test_any_error_is_no_notice_never_a_raise(tmp_path, breakage):
    d = _data(tmp_path)
    _mail(d, "msg_a1")
    kw = {}
    if breakage == "no-db":
        os.remove(d / "state" / "tasks.db")
    if breakage == "no-session":
        kw["session_of"] = lambda pane: ""
    if breakage == "bad-config":
        (d / "state" / "midturn-mail.json").write_text("{not json")
    if breakage == "no-pane":
        assert MM.run(str(d), "", tmp_dir=str(tmp_path / "msgs")) is None
        return
    out = _run(d, tmp_path, **kw)
    assert out is None or (breakage == "bad-config" and "msg_a1" in out)


def test_a_pane_that_is_no_seat_is_cached_too(tmp_path):
    d = _data(tmp_path)
    asked = []
    for _ in range(3):
        assert _run(d, tmp_path, session_of=lambda pane: asked.append(pane) or "") is None
    assert asked == [PANE]


def test_the_seat_lookup_is_cached_per_pane_until_the_registry_changes(tmp_path):
    d = _data(tmp_path)
    asked = []
    session_of = lambda pane: asked.append(pane) or SEAT  # noqa: E731
    for _ in range(3):
        _run(d, tmp_path, session_of=session_of)
    assert asked == [PANE]
    os.utime(d / "registry.json", (time.time() + 5, time.time() + 5))
    _run(d, tmp_path, session_of=session_of)
    assert asked == [PANE, PANE]


# ---- through the installed hook: state-event-hook.py on a real PostToolUse payload ---------------------------------

def _hook(d, tmp_path, event, pane=PANE):
    env = dict(os.environ, ORCHESTRA_DIR=str(d), TMUX_PANE=pane, TMPDIR=str(tmp_path))
    env.pop("ORCH_EVENTS_DIR", None)
    payload = {"hook_event_name": event, "session_id": "s1", "tool_name": "Bash", "tool_use_id": "t1"}
    return subprocess.run([sys.executable, str(HOOKS / "state-event-hook.py")], input=json.dumps(payload), env=env,
                          capture_output=True, text=True, timeout=30)


def _seed_seat_cache(d):
    """The pane's seat as the hook caches it, so the subprocess needs no tmux."""
    (d / "state" / "agent-events" / "panes" / f"mail-{PANE.lstrip('%')}.json").write_text(json.dumps(
        {"at": time.time(), "reg_mtime": os.stat(d / "registry.json").st_mtime, "seat": SEAT, "targets": [SEAT]}))


def test_the_hook_hands_the_mail_to_the_running_turn_as_additional_context(tmp_path):
    d = _data(tmp_path)
    _seed_seat_cache(d)
    _mail(d, "msg_h1", subject="status?")
    r = _hook(d, tmp_path, "PostToolUse")
    assert r.returncode == 0
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "PostToolUse"
    assert "[MAIL from runner | high] status? - read /tmp/agent-msg-msg_h1.md" in out["additionalContext"]
    assert _row(d, "msg_h1")["status"] == "delivered"
    assert json.loads((d / "state" / "agent-events" / "panes" / "77.json").read_text())["state"] == "working"
    Path("/tmp/agent-msg-msg_h1.md").unlink(missing_ok=True)


@pytest.mark.parametrize("event", ["PreToolUse", "Stop", "UserPromptSubmit", "PostToolUse"])
def test_the_hook_prints_nothing_without_mail_or_off_post_tool_use(tmp_path, event):
    d = _data(tmp_path)
    _seed_seat_cache(d)
    if event != "PostToolUse":
        _mail(d, "msg_h2")
    r = _hook(d, tmp_path, event)
    assert (r.returncode, r.stdout) == (0, "")
    if event != "PostToolUse":
        assert _row(d, "msg_h2")["status"] == "pending"
