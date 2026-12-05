"""/agents reads a waiting seat's screen again once its row is WAITING_RECHECK_S old, so a dialog that closes
without a hook event stops reading "needs you" within seconds, not at the next fleet sweep.

The case (12-05 15:54 Tulum): the gateway's own /model switch typed into gm, Claude Code asked "Switch model?
1. Yes / 2. No", and the switch answered it about a second later. Neither the dialog nor the answer fires a hook,
and overlay_hook_events serves a waiting row as swept, so gm read "needs you" until the next sweep (~25 s) and the
chat drew an "On screen" card over an idle screen. The fixtures are that dialog and the screen 1 s after "1",
captured on a scratch seat (Claude Code 2.1.284).
"""
import asyncio
import importlib.util
import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.dirname(_HERE))
import watch_gateway as wg  # noqa: E402
from test_gateway_scopes import _FakeRequest, _run  # noqa: E402

_FIX = os.path.join(_HERE, "fixtures", "model-switch")


def _detector():
    spec = importlib.util.spec_from_file_location("agent_status_for_recheck", os.path.join(_HERE, "agent-status.py"))
    mod = importlib.util.module_from_spec(spec)
    argv, sys.argv = sys.argv, ["agent-status.py"]
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.argv = argv
    return mod


def _screen(name):
    with open(os.path.join(_FIX, f"{name}.v2.1.284.ansi")) as f:
        return f.read()


def _row(state="waiting", read_at=100.0, **kw):
    r = {"id": "gm", "tmux_session": "gm", "state": state, "activity": "Waiting for confirmation", "tool": "",
         "confidence": "screen", "state_read_at": read_at, "state_age_s": 3, "has_pending_menu": True,
         "chip": {"name": "gm", "kind": "claude", "status": "needs_you"}}
    r.update(kw)
    return r


def test_the_fixtures_are_what_the_detector_reads():
    det = _detector()
    assert det.parse_status(_screen("dialog_open"), runtime="claude")["state"] == "waiting_permission"
    after = det.parse_status(_screen("answered_1s"), runtime="claude")
    assert after["state"] == "idle" and not after.get("pending_menu")


def test_a_waiting_row_whose_dialog_closed_reads_idle_on_the_recheck():
    det = _detector()
    reads = []

    def read_status(sess):
        reads.append(sess)
        return det.parse_status(_screen("answered_1s"), runtime="claude")

    rows, changed = wg.recheck_waiting_rows([_row()], read_status, {}, now=103.0)
    assert changed and reads == ["gm"]
    o = rows[0]
    assert o["state"] == "idle"
    assert "has_pending_menu" not in o
    assert o["state_read_at"] == 103.0
    assert o["state_source"] == "recheck"
    assert o["chip"]["status"] != "needs_you"


def test_a_dialog_still_open_stays_waiting_and_only_its_read_time_moves():
    det = _detector()
    rows, changed = wg.recheck_waiting_rows(
        [_row()], lambda s: det.parse_status(_screen("dialog_open"), runtime="claude"), {}, now=103.0)
    o = rows[0]
    assert changed
    assert (o["state"], o["has_pending_menu"], o["state_read_at"]) == ("waiting", True, 103.0)
    assert o["chip"]["status"] == "needs_you"


def test_only_due_waiting_rows_are_read():
    reads = []

    def read_status(sess):
        reads.append(sess)
        return {"state": "idle"}

    rows_in = [
        _row(id="fresh", tmux_session="fresh", read_at=102.0),            # read 1 s ago: not due
        _row(id="idle", tmux_session="idle", state="idle", has_pending_menu=None),
        _row(id="working", tmux_session="working", state="working", has_pending_menu=None),
        _row(id="old", tmux_session="old", read_at=90.0),
        {"id": "offline", "tmux_session": "offline", "state": "offline"},  # no read time: never read
    ]
    rows, changed = wg.recheck_waiting_rows(rows_in, read_status, {}, now=103.0)
    assert reads == ["old"]
    assert [r["state"] for r in rows] == ["waiting", "idle", "working", "idle", "offline"]
    assert rows_in[3]["state"] == "waiting", "rows are copied, never changed in place"


def test_a_menu_flag_alone_is_rechecked_too():
    rows, _ = wg.recheck_waiting_rows([_row(state="idle")], lambda s: {"state": "idle"}, {}, now=103.0)
    assert "has_pending_menu" not in rows[0]


def test_at_most_WAITING_RECHECK_MAX_rows_are_read():
    reads = []
    rows_in = [_row(id=f"s{i}", tmux_session=f"s{i}") for i in range(wg.WAITING_RECHECK_MAX + 3)]
    wg.recheck_waiting_rows(rows_in, lambda s: reads.append(s) or {"state": "idle"}, {}, now=103.0)
    assert len(reads) == wg.WAITING_RECHECK_MAX


def test_a_failed_read_keeps_the_row():
    def boom(_s):
        raise RuntimeError("tmux gone")

    row = _row()
    for read in (boom, lambda s: None, lambda s: {}):
        rows, changed = wg.recheck_waiting_rows([row], read, {}, now=103.0)
        assert rows[0] is row and not changed


def test_agents_starts_one_recheck_and_the_cache_takes_its_rows(monkeypatch):
    """GET /agents serves the swept row at once (it never waits on a screen read) and starts ONE recheck off the
    event loop; the next poll gets the rechecked row."""
    det = _detector()
    reads = []

    class _AS:
        def get_agent_status(self, sess):
            reads.append(sess)
            return det.parse_status(_screen("answered_1s"), runtime="claude")

    swept = [_row(read_at=time.time() - 5)]
    monkeypatch.setattr(wg, "_agent_status", lambda: _AS())
    monkeypatch.setattr(wg, "_agents_cache", {"data": swept, "at": time.time(), "reg_mtime": None,
                                              "event_mtime": None, "refreshing": True})
    monkeypatch.setattr(wg, "_waiting_recheck", {"running": False})
    monkeypatch.setattr(wg, "_registry_mtime", lambda: None)
    monkeypatch.setattr(wg, "_newest_event_mtime", lambda: None)
    monkeypatch.setattr(wg, "_may_see_usage", lambda req: False)
    monkeypatch.setattr(wg, "_authorized", lambda req: True)

    async def two_polls():
        first = json.loads((await wg.handle_agents(_FakeRequest("GET", "/agents"))).body)["agents"]
        for _ in range(200):                      # the recheck runs in the default executor
            if not wg._waiting_recheck["running"]:
                break
            await asyncio.sleep(0.01)
        second = json.loads((await wg.handle_agents(_FakeRequest("GET", "/agents"))).body)["agents"]
        return first, second

    first, second = _run(two_polls())
    assert first[0]["state"] == "waiting", "the request that starts the recheck is served the sweep"
    assert second[0]["state"] == "idle" and "has_pending_menu" not in second[0]
    assert reads == ["gm"], "one recheck, one screen read; the idle row is not read again"
