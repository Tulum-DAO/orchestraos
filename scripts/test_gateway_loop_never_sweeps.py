"""The gateway's event loop never waits on a fleet scan (gm msg_900f4074, the 2026-12-01 outage).

After the #763 restart at load ~55 the new gateway answered one /health, then ~10 requests in 10 minutes: with no
/agents listing cached yet, every /pending-approvals poll from the phone ran _perm_pseudo_rows' COLD path (one
get_agent_status per tmux session, each a `ps -t` fork at ~0.5 s) ON THE EVENT LOOP. Here:
- /pending-approvals, /agent-interrupt's state read and /terminal/ws's session listing run off the loop;
- the cold permission scan runs one at a time: a poll that arrives while one is sweeping gets its last answer;
- a SIGTERM arms a shutdown deadline (faulthandler dumps every thread's stack, then exits) so a stop that hangs
  names where it hung (gm msg_cd388544: the old gateway ignored TERM for 4 min). Armed once, 75 s by default.
Each loop test blocks the slow call on an Event and asks /health meanwhile: on the old code /health waits.
"""
import asyncio
import threading
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

import scripts.watch_gateway as G
from test_gateway_person_instant import _headers, box  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def _fresh_cold_scan_state(monkeypatch):
    monkeypatch.setattr(G, "_PERM_COLD_LAST", ())
    monkeypatch.setattr(G, "_SHUTDOWN_DEADLINE_ARMED", [])


def _health_while_blocked(box, block_setup, slow_request):
    """Start `slow_request` (its slow call blocks on an Event for up to 4 s), then GET /health: (status, seconds from
    the slow request's start to the health answer)."""
    gate = threading.Event()
    entered = threading.Event()
    block_setup(gate, entered)

    async def go():
        async with TestClient(TestServer(G.build_app())) as c:
            # timed from the START of the slow request: if its slow call runs on the loop, the loop (and this
            # coroutine's own polling) stalls until the call gives up, and that stall is what is measured.
            t0 = time.monotonic()
            slow = asyncio.ensure_future(slow_request(c))
            # the slow call has started (in a thread or on the loop: either way it is inside the blocked call)
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert entered.is_set(), "the slow call never started"
            try:
                r = await asyncio.wait_for(c.get("/health"), 3)
                status = r.status
            except asyncio.TimeoutError:
                status = None
            took = time.monotonic() - t0
            gate.set()
            await asyncio.wait_for(slow, 10)
            return status, took
    try:
        return asyncio.run(go())
    finally:
        gate.set()


def test_pending_approvals_never_runs_its_scan_on_the_loop(box, monkeypatch):
    def setup(gate, entered):
        def slow(request):
            entered.set()
            gate.wait(4)
            return []
        monkeypatch.setattr(G, "_pending_rows", slow)
    status, took = _health_while_blocked(box, setup, lambda c: c.get("/pending-approvals", headers=_headers(box)))
    assert status == 200 and took < 3.0, (status, took)   # the slow call holds 4 s


def test_agent_interrupt_reads_the_seat_state_off_the_loop(box, monkeypatch):
    class _Slow:
        def __init__(self, gate, entered):
            self.gate, self.entered = gate, entered

        def get_agent_status(self, sess, *a, **k):
            self.entered.set()
            self.gate.wait(4)
            return {"state": "idle"}

    def setup(gate, entered):
        monkeypatch.setattr(G, "_agent_status", lambda: _Slow(gate, entered))
    status, took = _health_while_blocked(
        box, setup, lambda c: c.post("/agent-interrupt", json={"session": "seat"}, headers=_headers(box)))
    assert status == 200 and took < 3.0, (status, took)   # the slow call holds 4 s


def test_terminal_ws_lists_sessions_off_the_loop(box, monkeypatch, tmp_path):
    from scripts.device_tokens import DeviceStore
    _, tok = DeviceStore(G.ORCH_DIR / "state" / "devices").mint("mac", ["admin", "inject"])
    monkeypatch.setattr(G, "_agent_file_peer_ok", lambda peer: True)

    def setup(gate, entered):
        def slow():
            entered.set()
            gate.wait(4)
            return [{"id": "a", "tmux_session": "seat-a"}]
        monkeypatch.setattr(G, "compute_agents", slow)
    status, took = _health_while_blocked(
        box, setup, lambda c: c.get("/terminal/ws?session=not-a-seat", headers={"Authorization": f"Bearer {tok}"}))
    assert status == 200 and took < 3.0, (status, took)   # the slow call holds 4 s


# ------------------------------------------------------------------ the cold permission scan, one at a time
class _CountingStatus:
    def __init__(self, gate=None, entered=None):
        self.calls, self.gate, self.entered = 0, gate, entered

    def get_agent_status(self, sess, *a, **k):
        self.calls += 1
        if self.entered is not None:
            self.entered.set()
        if self.gate is not None:
            self.gate.wait(10)
        return {"pending_menu": None}


def test_a_cold_scan_already_sweeping_is_not_started_a_second_time(monkeypatch, tmp_path):
    monkeypatch.setattr(G, "_PERM_INSTANCE_LEDGER", str(tmp_path / "ledger.json"), raising=False)
    monkeypatch.setitem(G._agents_cache, "data", None)
    monkeypatch.setattr(G, "_tmux_session_names", lambda: ["s1", "s2", "s3"])
    gate, entered = threading.Event(), threading.Event()
    st = _CountingStatus(gate, entered)
    monkeypatch.setattr(G, "_agent_status", lambda: st)
    first = threading.Thread(target=G._perm_pseudo_rows, daemon=True)
    first.start()
    try:
        assert entered.wait(5)
        out = {}
        second = threading.Thread(target=lambda: out.update(rows=G._perm_pseudo_rows()), daemon=True)
        second.start()
        second.join(2)
        assert not second.is_alive(), "a second poll started its own fleet sweep behind the first"
        assert out["rows"] == [] and st.calls == 1, (out, st.calls)
    finally:
        gate.set()
        first.join(10)
    assert st.calls == 3, "the first sweep still read every session"


def test_cold_scans_one_after_another_each_sweep(monkeypatch, tmp_path):
    monkeypatch.setattr(G, "_PERM_INSTANCE_LEDGER", str(tmp_path / "ledger.json"), raising=False)
    monkeypatch.setitem(G._agents_cache, "data", None)
    monkeypatch.setattr(G, "_tmux_session_names", lambda: ["s1", "s2"])
    st = _CountingStatus()
    monkeypatch.setattr(G, "_agent_status", lambda: st)
    G._perm_pseudo_rows()
    G._perm_pseudo_rows()
    assert st.calls == 4


def test_a_poll_behind_a_cold_sweep_gets_the_last_sweeps_rows(monkeypatch, tmp_path):
    monkeypatch.setattr(G, "_PERM_INSTANCE_LEDGER", str(tmp_path / "ledger.json"), raising=False)
    monkeypatch.setitem(G._agents_cache, "data", None)
    monkeypatch.setattr(G, "_tmux_session_names", lambda: ["s1"])
    monkeypatch.setattr(G, "_perm_pseudo_row", lambda sess, menu: {"id": "perm-" + sess, "kind": "permission"})

    class _Menu(_CountingStatus):
        def get_agent_status(self, sess, *a, **k):
            super().get_agent_status(sess)
            return {"pending_menu": {"kind": "permission", "question": "Run it?", "context": ""}}
    st = _Menu()
    monkeypatch.setattr(G, "_agent_status", lambda: st)
    rows = G._perm_pseudo_rows()
    assert [r["id"] for r in rows] == ["perm-s1"]
    assert G._PERM_COLD_SCAN_LOCK.acquire(blocking=False)       # a sweep is running (held by "someone else")
    try:
        again = G._perm_pseudo_rows()
    finally:
        G._PERM_COLD_SCAN_LOCK.release()
    assert [r["id"] for r in again] == ["perm-s1"] and st.calls == 1
    again[0]["id"] = "mutated"
    assert G._PERM_COLD_SCAN_LOCK.acquire(blocking=False)       # read the CACHE again, not a fresh sweep
    try:
        third = G._perm_pseudo_rows()
    finally:
        G._PERM_COLD_SCAN_LOCK.release()
    assert third[0]["id"] == "perm-s1" and st.calls == 1, "a caller's edit reached the shared copy"


# ------------------------------------------------------------------ a stop that hangs names where it hung
def test_sigterm_arms_the_shutdown_deadline_and_still_reaches_the_previous_handler(monkeypatch):
    import faulthandler
    import signal
    armed, prev_calls, installed = [], [], {}
    monkeypatch.setattr(faulthandler, "dump_traceback_later", lambda t, exit=False, **k: armed.append((t, exit)))
    monkeypatch.setattr(signal, "getsignal", lambda s: (lambda signum, frame: prev_calls.append(signum)))
    monkeypatch.setattr(signal, "signal", lambda s, h: installed.__setitem__(s, h))
    asyncio.run(G._install_shutdown_deadline(None))
    handler = installed[signal.SIGTERM]
    handler(signal.SIGTERM, None)
    handler(signal.SIGTERM, None)                                  # a second TERM must not restart the timer
    assert armed == [(G.SHUTDOWN_DEADLINE_S, True)]
    assert prev_calls == [signal.SIGTERM, signal.SIGTERM], "the loop's own SIGTERM handling must still run"


def test_the_deadline_hook_is_wired_by_main_not_by_build_app():
    """build_app() serves every test: a hook there would replace the test process's own SIGTERM handler."""
    assert G._install_shutdown_deadline not in list(G.build_app().on_startup)
    import inspect
    assert "_install_shutdown_deadline" in inspect.getsource(G.main)


@pytest.mark.parametrize("raw,want", [(None, 75.0), ("x", 75.0), ("nan", 75.0), ("1", 5.0), ("45", 45.0),
                                      ("9999", 300.0)])
def test_the_deadline_env_var_never_stops_the_boot(raw, want):
    assert G._shutdown_deadline_s(raw) == want


def test_the_default_deadline_outlasts_aiohttps_own_shutdown_wait():
    assert G.SHUTDOWN_DEADLINE_S > 60.0 or "WATCH_GATEWAY_SHUTDOWN_DEADLINE_S" in __import__("os").environ


def test_the_cached_rows_are_rebound_whole_never_edited_in_place(monkeypatch, tmp_path):
    monkeypatch.setattr(G, "_PERM_INSTANCE_LEDGER", str(tmp_path / "ledger.json"), raising=False)
    monkeypatch.setitem(G._agents_cache, "data", None)
    monkeypatch.setattr(G, "_tmux_session_names", lambda: ["s1"])
    monkeypatch.setattr(G, "_agent_status", lambda: _CountingStatus())
    before = ({"id": "perm-old"},)
    monkeypatch.setattr(G, "_PERM_COLD_LAST", before)
    G._perm_pseudo_rows()
    assert isinstance(G._PERM_COLD_LAST, tuple) and G._PERM_COLD_LAST == ()   # rebound, not edited in place
    assert before == ({"id": "perm-old"},), "a row of the old tuple a reader may hold was changed"
