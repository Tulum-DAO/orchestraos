"""The gateway names what holds its event loop (gm msg_8f3f079a: an 8.8 s freeze during an Arturo call on 2026-12-15,
with no request in the gap to blame).

A heartbeat on the loop stamps the time; a watchdog thread logs the LOOP THREAD's stack when the beat is LOOP_STALL_S
late, again every LOOP_STALL_REDUMP_S while it lasts (at most LOOP_STALL_MAX_DUMPS), and one line when it ends.
Frames only: file, line, function and the source line, never a local variable.
"""
import asyncio
import logging
import threading
import time

import pytest

import scripts.watch_gateway as G

LOCAL_VALUE = "LOCAL-9d2c-not-in-source"


class _Log:
    def __init__(self):
        self.lines = []

    def warning(self, msg):
        self.lines.append(msg)

    info = warning


def _held_here(ev, value):
    held = value            # a local the stack line must never show
    ev.wait(10)
    return held


@pytest.fixture
def held_thread():
    ev = threading.Event()
    t = threading.Thread(target=_held_here, args=(ev, LOCAL_VALUE), daemon=True)
    t.start()
    time.sleep(0.05)
    yield t
    ev.set()
    t.join(5)


def test_a_stall_is_dumped_with_the_held_threads_stack_and_never_a_local(held_thread):
    now = [0.0]
    out = _Log()
    wd = G.LoopWatchdog(held_thread.ident, 2.0, clock=lambda: now[0], logger=out)
    now[0] = 1.9
    wd.check()
    assert out.lines == []
    now[0] = 2.5
    wd.check()
    assert [l.split(":")[1].strip()[:7] for l in out.lines] == ["no beat", "other t"]
    line = out.lines[0]
    assert line.startswith("loop-stall: no beat for 2.5 s (dump 1)")
    assert "_held_here" in line and "ev.wait(10)" in line and "test_gateway_loop_watchdog.py" in line
    assert LOCAL_VALUE not in line


def test_the_first_dump_also_names_the_other_threads_once(held_thread):
    """The loop may be waiting on a lock another thread holds: dump 1 lists the others (here the held thread, seen
    from a watchdog that watches a different, idle thread id)."""
    now = [0.0]
    out = _Log()
    wd = G.LoopWatchdog(-1, 2.0, clock=lambda: now[0], logger=out)
    for t in (2.5, 7.6):
        now[0] = t
        wd.check()
    others = [l for l in out.lines if l.startswith("loop-stall: other threads: ")]
    assert len(others) == 1 and "_held_here" in others[0] and LOCAL_VALUE not in others[0]


def test_a_long_stall_is_redumped_a_few_times_then_reports_its_end(held_thread):
    now = [0.0]
    out = _Log()
    wd = G.LoopWatchdog(held_thread.ident, 2.0, clock=lambda: now[0], logger=out)
    for t in (2.5, 3.0, 7.4, 7.6, 12.7, 30.0, 60.0):
        now[0] = t
        wd.check()
    dumps = [l for l in out.lines if "no beat" in l]
    assert [l.split("(dump ")[1][0] for l in dumps] == ["1", "2", "3"], out.lines
    out.lines = [l for l in out.lines if not l.startswith("loop-stall: other threads")]
    now[0] = 61.0
    wd.beat()
    now[0] = 61.2
    wd.check()
    assert out.lines[-1] == "loop-stall: ended, the loop was held 61.0 s"
    now[0] = 61.4
    wd.check()
    assert out.lines[-1] == "loop-stall: ended, the loop was held 61.0 s" and len(out.lines) == 4


def test_a_second_stall_starts_its_own_dumps(held_thread):
    now = [0.0]
    out = _Log()
    wd = G.LoopWatchdog(held_thread.ident, 2.0, clock=lambda: now[0], logger=out)
    for t in (2.5, 7.6, 12.7):
        now[0] = t
        wd.check()
    now[0] = 13.0
    wd.beat()
    now[0] = 13.1
    wd.check()
    now[0] = 15.5
    wd.check()
    dumps = [l for l in out.lines if "no beat" in l]
    assert dumps[-1].startswith("loop-stall: no beat for 2.5 s (dump 1)")


def _sab_block_loop():
    time.sleep(1.5)


def test_the_real_hook_names_the_call_that_blocked_the_loop(monkeypatch, caplog):
    from aiohttp import web
    monkeypatch.setattr(G, "LOOP_STALL_S", 0.5)
    caplog.set_level(logging.INFO, logger="watch_gateway")

    async def go():
        app = web.Application()
        await G._install_loop_watchdog(app)
        await asyncio.sleep(0.6)            # a few beats
        _sab_block_loop()                   # the loop is held here for 1.5 s
        await asyncio.sleep(0.8)            # beats again: the end line
        for cb in app.on_cleanup:
            await cb(app)
    asyncio.run(go())
    msgs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("loop-stall")]
    dumps = [m for m in msgs if "no beat" in m]
    assert dumps and "_sab_block_loop" in dumps[0] and "time.sleep(1.5)" in dumps[0], msgs
    assert any(m.startswith("loop-stall: ended, the loop was held 1.") for m in msgs), msgs


def test_off_means_no_thread_and_no_task(monkeypatch):
    from aiohttp import web
    monkeypatch.setattr(G, "LOOP_STALL_S", 0.0)
    before = {t.name for t in threading.enumerate()}

    async def go():
        app = web.Application()
        n = len(app.on_cleanup)
        await G._install_loop_watchdog(app)
        return len(app.on_cleanup) - n
    assert asyncio.run(go()) == 0
    assert "loop-stall-watchdog" not in {t.name for t in threading.enumerate()} - before


@pytest.mark.parametrize("raw,want", [("2", 2.0), ("0", 0.0), ("-1", 0.0), ("0.1", 0.5), ("999", 60.0),
                                      ("nan", 2.0), ("x", 2.0), (None, 2.0)])
def test_the_threshold_setting(raw, want):
    assert G._loop_stall_s(raw) == want


def test_main_wires_the_watchdog():
    import inspect
    assert "app.on_startup.append(_install_loop_watchdog)" in inspect.getsource(G.main)
