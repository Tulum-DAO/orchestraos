"""Send-time delivery: a fresh critical/high/medium message to an IDLE seat is typed in by its own short
process right after the send, through the router's own gates and the shared pane lock, instead of
waiting for a router pass. Busy or held seats are left to the router untouched; one message is typed
in once, ever (store.claim is the lock).

Temp store, a fake router (the gate functions are stubs that record calls): nothing touches tmux, the
live store or the live router."""
import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (str(ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)
import msg_store as ms  # noqa: E402
import send_time_delivery as std  # noqa: E402
from test_msg_store_kick_on_send import SCHEMA  # noqa: E402  (the bus schema the store migrates from)


@pytest.fixture
def store(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    monkeypatch.setenv("ORCHESTRA_DIR", str(data))
    monkeypatch.setenv("MSG_STORE_NO_KICK", "1")
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.delenv("SEND_TIME_DELIVERY", raising=False)
    db = data / "state" / "tasks.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(SCHEMA)
    conn.close()
    s = ms.MessageStore(db_path=str(db))
    s.migrate()
    s._data = data
    return s


class FakeRouter(SimpleNamespace):
    """The router functions send-time delivery calls. Defaults = an idle, reachable, plain seat."""

    def __init__(self, **kw):
        self.calls = []
        self.cooldowns = {}
        defaults = dict(
            INFRA=set(), COOLDOWN_SECONDS=60,
            live_sessions=lambda: {"bob"},
            load_agent_meta=lambda: {},
            resolve_delivery_target=lambda agent, sessions, meta: (agent, None, "direct"),
            agent_for_session=lambda session, meta: session,
            is_service_target=lambda agent, cache=None: False,
            routing_runtime=lambda agent, meta=None: "claude",
            headless_seat_for=lambda session, runtime=None: None,
            is_digest_session=lambda session: False,
            load_charter=lambda agent: None,
            _is_held_row=lambda msg: False,
            client_presence=lambda: {},
            attached_presence_hold=lambda client_age, session, now: None,
            agent_is_idle=lambda session, runtime="claude": True,
            injection_text=lambda msg, store: f"[MSG from {msg['from_agent']}] {msg['subject']}",
            log=lambda m: self.calls.append(("log", m)),
            telegram=lambda t: self.calls.append(("telegram", t)),
            load_env_telegram=lambda: self.calls.append(("load_env_telegram",)),
            session_info=lambda: {"bob": (0, 1e9)},
            BREATHE_WINDOW_S=120,
            _breathe_exempt=lambda msg: msg.get("priority") in ("critical", "high"),
        )
        defaults.update(kw)
        super().__init__(**defaults)
        self.inject_result = kw.pop("inject_result", "submitted")

    def inject(self, session, text, runtime="claude", pre_paste=None, msg_id=None):
        self.calls.append(("inject", session, text, runtime, msg_id))
        return self.inject_result

    def load_cooldowns(self):
        return dict(self.cooldowns)

    def save_cooldowns(self, cd):
        self.cooldowns = dict(cd)


def _send(s, priority="high", **kw):
    return s.send("alice", "bob", "message", subject=kw.pop("subject", "hello"),
                  body=kw.pop("body", "a real body"), priority=priority, **kw)


def _injects(r):
    return [c for c in r.calls if c[0] == "inject"]


def test_idle_seat_gets_the_message_typed_in_and_marked_delivered(store):
    mid = _send(store)
    r = FakeRouter()
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "delivered"
    assert _injects(r) == [("inject", "bob", "[MSG from alice] hello", "claude", mid)]
    row = store.get(mid)
    assert row["status"] == "delivered" and row["attempted_at"] and row["delivered_at"]
    meta = json.loads(row["metadata"])
    assert meta["delivery_path"] == "send-time"
    assert r.cooldowns["bob"] == 1000.0          # the router's per-seat cooldown sees it


@pytest.mark.parametrize("priority", ["critical", "high", "medium"])
def test_every_priority_but_low_is_attempted(store, priority):
    mid = _send(store, priority=priority)
    assert std.attempt(mid, store=store, router=FakeRouter(), now=1000.0) == "delivered"


def test_low_priority_is_left_to_the_router(store):
    mid = _send(store, priority="low")
    r = FakeRouter()
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "skipped:priority"
    assert _injects(r) == [] and store.get(mid)["status"] == "pending"


def test_busy_seat_is_untouched_for_the_router(store):
    mid = _send(store)
    r = FakeRouter(agent_is_idle=lambda session, runtime="claude": False)
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "held:not-idle"
    row = store.get(mid)
    assert _injects(r) == []
    assert row["status"] == "pending" and row["attempted_at"] is None   # router path unchanged


def test_a_person_typing_in_the_seat_holds_it(store):
    mid = _send(store)
    r = FakeRouter(attached_presence_hold=lambda c, s, n: "client active 3s ago")
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "held:attached-active"
    assert _injects(r) == [] and store.get(mid)["status"] == "pending"


def test_a_seat_that_just_got_mail_waits_out_its_cooldown(store):
    mid = _send(store)
    r = FakeRouter()
    r.cooldowns = {"bob": 990.0}
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "held:cooldown"
    assert _injects(r) == []


def test_a_message_already_taken_is_never_typed_twice(store):
    mid = _send(store)
    assert store.claim(mid)                      # the router (or another attempt) got there first
    r = FakeRouter()
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "skipped:not-pending"
    assert _injects(r) == []


def test_a_claim_lost_between_the_read_and_the_paste_types_nothing(store, monkeypatch):
    mid = _send(store)
    monkeypatch.setattr(store, "claim", lambda _id: False)
    r = FakeRouter()
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "skipped:raced"
    assert _injects(r) == []


def test_a_held_pane_gives_the_row_back_to_the_router(store):
    mid = _send(store)
    r = FakeRouter(inject_result="held")
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "held:pane"
    assert store.get(mid)["status"] == "pending"


def test_a_paste_that_never_landed_gets_the_routers_own_failure_outcome(store):
    mid = _send(store)
    r = FakeRouter(inject_result="failed")
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "failed"
    row = store.get(mid)
    assert row["status"] == "pending" and row["retry_count"] == 1   # retried by the router, budget counted


@pytest.mark.parametrize("kw,outcome", [
    (dict(resolve_delivery_target=lambda a, s, m: (None, None, "no-live-head")), "skipped:target"),
    (dict(resolve_delivery_target=lambda a, s, m: ("bob-g2", "bob", "forward")), "skipped:target"),
    (dict(live_sessions=lambda: set()), "skipped:target"),
    (dict(is_service_target=lambda a, cache=None: True), "skipped:service"),
    (dict(headless_seat_for=lambda s, runtime=None: {"seat": s}), "skipped:headless"),
    (dict(is_digest_session=lambda s: True), "skipped:digest"),
    (dict(load_charter=lambda a: {"lane": "x"}), "skipped:charter"),
    (dict(_is_held_row=lambda m: True), "skipped:held-row"),
])
def test_anything_the_router_treats_specially_is_left_to_it(store, kw, outcome):
    mid = _send(store)
    r = FakeRouter(**kw)
    assert std.attempt(mid, store=store, router=r, now=1000.0) == outcome
    assert _injects(r) == [] and store.get(mid)["status"] == "pending"


def test_kill_switch_env_and_file(store, monkeypatch):
    mid = _send(store)
    r = FakeRouter()
    monkeypatch.setenv("SEND_TIME_DELIVERY", "off")
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "skipped:disabled"
    monkeypatch.delenv("SEND_TIME_DELIVERY")
    (store._data / "state" / "send-time-delivery.disabled").write_text("")
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "skipped:disabled"
    assert _injects(r) == []


def test_the_real_router_has_every_name_send_time_delivery_calls():
    """The fake above must not hide a rename: every attribute attempt() reads exists in the router."""
    spec = importlib.util.spec_from_file_location("mr_std_names", HERE / "message-router.py")
    mr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mr)
    missing = [n for n in std.ROUTER_NAMES if not hasattr(mr, n)]
    assert missing == []


# --- the send side: msg_store spawns the attempt, detached, only for the installed bus ---

@pytest.fixture
def install(tmp_path, monkeypatch):
    data = tmp_path / "install-data"
    (data / "state").mkdir(parents=True)
    cfg = tmp_path / "orchestra.toml"
    cfg.write_text("")
    calls = []

    class FakePopen:
        def __init__(self, cmd, **kw):
            calls.append((cmd, kw))

    import subprocess
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(cfg))
    monkeypatch.delenv("ORCHESTRA_ROOT", raising=False)
    monkeypatch.delenv("SEND_TIME_DELIVERY", raising=False)
    monkeypatch.setattr(ms, "_data_dir", lambda include_env=True: data)
    monkeypatch.setattr(ms, "_kick_suppressed", lambda: False)
    return data, calls


def test_send_spawns_one_detached_attempt_for_the_installed_bus(install):
    data, calls = install
    ms.deliver_at_send(str(data / "state" / "tasks.db"), "msg_abc_1", "high", "bob/../x")
    assert len(calls) == 1
    cmd, kw = calls[0]
    assert cmd[-2:] == [str(ROOT / "scripts" / "send_time_delivery.py"), "msg_abc_1"]
    import shutil
    if shutil.which("flock"):                     # one attempt per seat at a time; the seat name is a safe filename
        i = cmd.index("flock")
        assert cmd[i + 1] == "-n" and cmd[i + 2].endswith("orchestra-send-time-bob_.._x.lock")
    assert kw["env"]["ORCHESTRA_DIR"] == str(data) and "MSG_DB_PATH" not in kw["env"]
    assert kw["start_new_session"] is True and kw["cwd"] == str(ROOT)


def test_send_never_spawns_for_low_a_scratch_store_or_when_switched_off(install, tmp_path, monkeypatch):
    data, calls = install
    ms.deliver_at_send(str(data / "state" / "tasks.db"), "msg_abc_1", "low")
    ms.deliver_at_send(str(tmp_path / "scratch" / "tasks.db"), "msg_abc_1", "high")
    monkeypatch.setenv("SEND_TIME_DELIVERY", "off")
    ms.deliver_at_send(str(data / "state" / "tasks.db"), "msg_abc_1", "high")
    monkeypatch.delenv("SEND_TIME_DELIVERY")
    (data / "state" / "send-time-delivery.disabled").write_text("")
    ms.deliver_at_send(str(data / "state" / "tasks.db"), "msg_abc_1", "high")
    assert calls == []


def test_send_calls_deliver_at_send_before_the_kick(store, monkeypatch):
    order = []
    monkeypatch.setattr(ms, "deliver_at_send", lambda p, mid, pri, to: order.append(("send-time", mid, pri, to)))
    monkeypatch.setattr(ms, "kick_router_after_send", lambda p: order.append(("kick",)))
    mid = _send(store, priority="medium")
    assert order == [("send-time", mid, "medium", "bob"), ("kick",)]


def test_a_spawn_failure_never_breaks_a_send(store, monkeypatch):
    def boom(*a):
        raise OSError("no python")
    monkeypatch.setattr(ms, "_kick_suppressed", lambda: False)
    monkeypatch.setattr(ms, "_kick_target", boom)
    mid = _send(store)
    assert store.get(mid)["status"] == "pending"


def test_an_older_message_to_the_same_seat_goes_first(store):
    """Review BLOCK on #734: the router delivers by priority then age; a later send must not jump the queue."""
    first = _send(store, priority="medium", subject="do X")
    second = _send(store, priority="medium", subject="cancel X")
    r = FakeRouter()
    assert std.attempt(second, store=store, router=r, now=1000.0) == "skipped:queued-behind"
    assert std.attempt(first, store=store, router=r, now=1000.0) == "delivered"
    assert [c[4] for c in _injects(r)] == [first]


def test_a_more_urgent_pending_message_goes_first(store):
    urgent = _send(store, priority="critical", subject="stop")
    later = _send(store, priority="high", subject="fyi")
    assert store.claim(urgent) is True and store.defer(urgent) is True   # pending, just not yet delivered
    r = FakeRouter()
    assert std.attempt(later, store=store, router=r, now=1000.0) == "skipped:queued-behind"


def test_medium_mail_waits_out_the_breathe_window_like_the_router(store):
    """Review BLOCK on #734: only critical, high and held rows skip the breathe window (docs/DELIVERY.md)."""
    mid = _send(store, priority="medium")
    r = FakeRouter(session_info=lambda: {"bob": (0, 30.0)})
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "held:breathe-window"
    assert _injects(r) == []


def test_high_mail_skips_the_breathe_window_like_the_router(store):
    mid = _send(store, priority="high")
    r = FakeRouter(session_info=lambda: {"bob": (0, 30.0)})
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "delivered"


def test_a_stuck_send_loads_the_telegram_env_before_alerting(store):
    mid = _send(store)
    r = FakeRouter(inject_result="stuck")
    assert std.attempt(mid, store=store, router=r, now=1000.0) == "stuck"
    names = [c[0] for c in r.calls]
    assert "load_env_telegram" in names and names.index("load_env_telegram") < names.index("telegram")


def test_router_cooldown_save_merges_and_keeps_the_newest_stamp(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("mr_std_cooldown", HERE / "message-router.py")
    mr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mr)
    monkeypatch.setattr(mr, "COOLDOWN_FILE", tmp_path / "cooldowns.json")
    mr.save_cooldowns({"a": 100.0, "b": 100.0})     # the router's pass-start dict
    mr.save_cooldowns({"b": 200.0})                 # send-time stamps b mid-pass
    mr.save_cooldowns({"a": 150.0, "b": 100.0})     # the router saves its (stale for b) dict at pass end
    assert json.loads((tmp_path / "cooldowns.json").read_text()) == {"a": 150.0, "b": 200.0}
