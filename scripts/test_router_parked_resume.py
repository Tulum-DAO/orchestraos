"""Mail to a PARKED seat wakes it and is delivered as its first prompt, in the same router pass.

A memory ceiling parks an idle seat: its tmux session is closed and $ORCHESTRA_DIR/state/parked/<root>.json
is left behind. Before this, the router saw no live session and held the row until something else
reopened the seat. Now the pass calls the resume helper once and delivers.

Real main() on a temp store. The wake is the real detached runner (scripts/parked_resume.py run), which
calls a stub helper (ORCHESTRA_RESUME_HELPER) that "reopens" the session by writing a file the stubbed
tmux read checks, as the real helper's spawn makes the session appear. Nothing touches tmux or live state."""
import importlib.util
import json
import sqlite3
import sys
import textwrap
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (str(ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)
from test_msg_store_kick_on_send import SCHEMA  # noqa: E402

SEAT = "dev-parked"
OTHER = "dev-awake"

HELPER = textwrap.dedent("""\
    import json, os, sys, time
    data = os.environ["ORCHESTRA_DIR"]
    with open(os.path.join(data, "helper-calls.jsonl"), "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
    mode = open(os.path.join(data, "helper-mode")).read().strip()
    root = sys.argv[2]
    if mode == "fail":
        print(json.dumps({"root": root, "action": "failed", "ms": 5}))
        sys.exit(1)
    if mode == "slow":
        time.sleep(3.0)
    if mode == "slowfail":
        time.sleep(3.0)
        print(json.dumps({"root": root, "action": "failed", "ms": 3000}))
        sys.exit(1)
    if mode == "gone":
        print(json.dumps({"root": root, "action": "not-parked", "ms": 1}))
        sys.exit(2)
    time.sleep(float(os.environ.get("STUB_RESUME_S", "0")))
    open(os.path.join(data, "up-" + root), "w").close()
    os.remove(os.path.join(data, "state", "parked", root + ".json"))
    print(json.dumps({"root": root, "action": "resumed", "ms": 3000}))
    """)


@pytest.fixture
def MR(monkeypatch, tmp_path):
    data = tmp_path / "data"
    (data / "state" / "parked").mkdir(parents=True)
    monkeypatch.setenv("ORCHESTRA_DIR", str(data))
    monkeypatch.setenv("ORCH_DIR", str(data))
    monkeypatch.setenv("MSG_STORE_NO_KICK", "1")
    monkeypatch.delenv("TMUX_PANE", raising=False)
    helper = tmp_path / "helper.py"
    helper.write_text(HELPER)
    monkeypatch.setenv("ORCHESTRA_RESUME_HELPER", str(helper))
    (data / "helper-mode").write_text("ok")
    spec = importlib.util.spec_from_file_location("mr_parked_resume", HERE / "message-router.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    db = data / "state" / "tasks.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(SCHEMA)
    conn.close()
    store = m.MessageStore(db_path=str(db))
    store.migrate()
    for attr, name in (("LOCKFILE", "router.lock"), ("COOLDOWN_FILE", "cooldowns.json"),
                       ("ALERT_FILE", "alerts.json"), ("HOLD_FILE", "holds.json"),
                       ("HOLD_FILE_LEGACY", "holds-legacy.json"), ("DOWN_FILE", "downs.json")):
        monkeypatch.setattr(m, attr, tmp_path / name)
    monkeypatch.setattr(m, "MessageStore", lambda: store)

    def live():
        return {OTHER} | {p.name[3:] for p in data.glob("up-*")}

    def resolve(agent, sessions, meta):
        sess = agent.rsplit("-g", 1)[0] if agent.rsplit("-g", 1)[-1].isdigit() else agent
        if sess in sessions:
            return (sess, None if sess == agent else agent, "direct-live")
        return (None, agent, "no-live-head")

    m._injected, m._inject_at, m._pages, m._lines = [], [], [], []
    for name, fn in dict(
            load_env_telegram=lambda: None, live_sessions=live,
            # A session the helper just opened has been quiet for 3 s: inside the breathe window.
            session_info=lambda: {s: (0, 3.0) for s in live()}, client_presence=lambda: {},
            load_agent_meta=lambda: {f"{SEAT}-g7": {"lineage_root": SEAT}},
            resolve_delivery_target=resolve,
            agent_for_session=lambda session, meta: session,
            is_service_target=lambda agent, cache=None: False,
            headless_seat_for=lambda session, runtime=None: None,
            cleanup_stuck_injection=lambda *a, **k: None, submit_stuck_bot_nudge=lambda *a, **k: None,
            agent_is_idle=lambda session, runtime="claude": True, is_digest_session=lambda s: False,
            injection_text=lambda msg, store: f"[MSG] {msg['id']}", telegram=lambda t: None,
            capture_text=lambda session: "", confirm_processing=lambda *a, **k: True,
            inject=lambda session, text, runtime="claude", **kw: (m._injected.append((session, text)),
                                                                  m._inject_at.append(time.monotonic()))[0] or "submitted",
            _send_page=lambda to, s, b: m._pages.append((to, s, b)),
            handle_no_delivery=lambda *a, **k: None,
            log=lambda msg: m._lines.append(msg)).items():
        monkeypatch.setattr(m, name, fn)
    monkeypatch.setattr(m.pane_reachability, "note_recovered", lambda s: None)
    m._store, m._data = store, data
    return m


def _settle(MR, root=SEAT, timeout=15):
    """Wait for a runner the pass stopped waiting for to record its result."""
    import parked_resume
    end = time.monotonic() + timeout
    while parked_resume.wake_status(root)[0] == "running" and time.monotonic() < end:
        time.sleep(0.1)


def _park(MR, root=SEAT):
    (MR._data / "state" / "parked" / f"{root}.json").write_text(json.dumps({
        "schema": 1, "root": root, "tmux_session": root, "runtime": "claude",
        "session_id": "00000000-0000-4000-8000-000000000001", "parked_at": "2026-12-11T04:00:00Z",
        "parked_by": "memory-ceiling", "reason": "test", "freed_mb": 1}))


def _calls(MR):
    p = MR._data / "helper-calls.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_high_mail_to_a_parked_seat_wakes_it_and_is_delivered_within_10_s(MR, monkeypatch):
    monkeypatch.setenv("STUB_RESUME_S", "3.0")        # the measured `claude --resume` to composer
    _park(MR)
    mid = MR._store.send("gm", SEAT, "message", subject="wake up", body="a real body", priority="high")
    t0 = time.monotonic()
    MR.main()
    took = time.monotonic() - t0
    assert _calls(MR) == [["resume", SEAT, "--why", f"mail:{mid}"]]
    assert MR._injected == [(SEAT, f"[MSG] {mid}")]
    assert MR._store.get(mid)["status"] in ("delivered", "acknowledged")
    assert took < 10, f"woke + delivered in {took:.1f} s"
    assert not (MR._data / "state" / "parked" / f"{SEAT}.json").exists()
    assert MR._pages == []


@pytest.mark.parametrize("priority", ["medium", "low"])
def test_every_priority_wakes_the_seat(MR, priority):
    _park(MR)
    mid = MR._store.send("gm", SEAT, "message", subject="s", body="a real body", priority=priority)
    MR.main()
    assert len(_calls(MR)) == 1
    assert MR._injected == [(SEAT, f"[MSG] {mid}")]


def test_an_alias_address_wakes_its_parked_root(MR):
    _park(MR)
    mid = MR._store.send("gm", f"{SEAT}-g7", "message", subject="s", body="a real body", priority="high")
    MR.main()
    assert _calls(MR) == [["resume", SEAT, "--why", f"mail:{mid}"]]
    assert [s for s, _ in MR._injected] == [SEAT]


def test_an_alias_with_no_lineage_entry_still_finds_its_root(MR):
    _park(MR)
    mid = MR._store.send("gm", f"{SEAT}-g9", "message", subject="s", body="a real body", priority="high")
    MR.main()
    assert _calls(MR) == [["resume", SEAT, "--why", f"mail:{mid}"]]


def test_a_failed_wake_keeps_the_row_pending_tells_gm_once_and_backs_off(MR, monkeypatch):
    (MR._data / "helper-mode").write_text("fail")
    _park(MR)
    a = MR._store.send("gm", SEAT, "message", subject="one", body="a real body", priority="high")
    b = MR._store.send("pm-x", SEAT, "message", subject="two", body="a real body", priority="high")
    MR.main()
    assert len(_calls(MR)) == 1                      # one wake per root, not one per row
    MR.main()
    assert len(_calls(MR)) == 1                      # backing off: no new wake on the next pass
    monkeypatch.setattr(MR.parked_resume, "BACKOFF_S", 0.0)
    MR.main()
    assert len(_calls(MR)) == 2                      # after the backoff it is tried again
    assert MR._injected == []
    assert MR._store.get(a)["status"] == "pending" and MR._store.get(b)["status"] == "pending"
    assert [p[0] for p in MR._pages] == ["gm"]       # once per episode, not per pass
    assert SEAT in MR._pages[0][1]


def test_a_success_ends_the_episode_so_a_later_failure_alarms_again(MR, monkeypatch):
    monkeypatch.setattr(MR.parked_resume, "BACKOFF_S", 0.0)
    (MR._data / "helper-mode").write_text("fail")
    _park(MR)
    MR._store.send("gm", SEAT, "message", subject="one", body="a real body", priority="high")
    MR.main()
    (MR._data / "helper-mode").write_text("ok")
    MR.main()
    assert len(MR._injected) == 1
    (MR._data / f"up-{SEAT}").unlink()               # parked again later, and this wake fails
    _park(MR)
    (MR._data / "helper-mode").write_text("fail")
    MR._store.send("gm", SEAT, "message", subject="two", body="a real body", priority="high")
    MR.main()
    assert len(MR._pages) == 2


def test_a_seat_brought_back_another_way_ends_the_episode(MR):
    """Revive, the dashboard's /wake or a hand spawn: the next delivery to the seat ends the episode."""
    (MR._data / "helper-mode").write_text("fail")
    _park(MR)
    MR._store.send("gm", SEAT, "message", subject="one", body="a real body", priority="high")
    MR.main()
    assert len(MR._pages) == 1
    (MR._data / f"up-{SEAT}").touch()
    (MR._data / "state" / "parked" / f"{SEAT}.json").unlink()
    MR.main()
    assert [s for s, _ in MR._injected] == [SEAT]
    (MR._data / f"up-{SEAT}").unlink()
    _park(MR)
    MR._store.send("gm", SEAT, "message", subject="two", body="a real body", priority="high")
    MR.main()
    assert len(MR._pages) == 2                        # a new episode alarms again


def test_a_slow_wake_never_holds_the_pass_and_the_next_pass_delivers(MR, monkeypatch):
    monkeypatch.setattr(MR.parked_resume, "WAKE_WAIT_S", 0.5)
    (MR._data / "helper-mode").write_text("slow")     # 3 s, past the pass's wait
    _park(MR)
    mid = MR._store.send("gm", SEAT, "message", subject="s", body="a real body", priority="high")
    t0 = time.monotonic()
    MR.main()
    assert time.monotonic() - t0 < 2.5, "the pass waited for the whole wake"
    assert MR._injected == [] and MR._store.get(mid)["status"] == "pending"
    _settle(MR)
    MR.main()
    assert len(_calls(MR)) == 1                      # the seat is up: delivered with no second wake
    assert MR._injected == [(SEAT, f"[MSG] {mid}")]
    assert MR._pages == []


def test_two_parked_seats_in_one_pass_both_wake(MR):
    _park(MR)
    _park(MR, "dev-parked2")
    a = MR._store.send("gm", SEAT, "message", subject="a", body="a real body", priority="high")
    b = MR._store.send("gm", "dev-parked2", "message", subject="b", body="a real body", priority="high")
    MR.main()
    assert sorted(c[1] for c in _calls(MR)) == ["dev-parked", "dev-parked2"]
    assert sorted(s for s, _ in MR._injected) == ["dev-parked", "dev-parked2"]
    assert MR._store.get(a)["status"] != "pending" and MR._store.get(b)["status"] != "pending"


def test_a_runner_that_died_without_a_result_is_a_failed_wake(MR):
    import parked_resume
    _park(MR)
    parked_resume._write_json(parked_resume._state_path(SEAT), {
        "root": SEAT, "msg_id": "x", "started_ts": time.time() - 600, "pid": 2 ** 22 + 1, "done": False})
    mid = MR._store.send("gm", SEAT, "message", subject="s", body="a real body", priority="high")
    MR.main()
    assert len(MR._pages) == 1 and "without a result" in MR._pages[0][2]
    assert MR._injected == [(SEAT, f"[MSG] {mid}")]   # and a fresh wake was started at once


def test_a_seat_with_no_parked_file_never_calls_the_helper(MR):
    mid = MR._store.send("gm", SEAT, "message", subject="s", body="a real body", priority="high")
    MR.main()
    assert _calls(MR) == []
    assert MR._injected == []
    assert MR._store.get(mid)["status"] == "pending"


def test_a_live_seat_never_calls_the_helper_even_with_a_stale_parked_file(MR):
    _park(MR, OTHER)
    MR._store.send("gm", OTHER, "message", subject="s", body="a real body", priority="high")
    MR.main()
    assert _calls(MR) == []
    assert [s for s, _ in MR._injected] == [OTHER]


def test_a_live_seat_still_keeps_its_breathe_window(MR):
    """The quiet-wait skip is only for a seat THIS pass woke: an awake seat 3 s after its turn waits."""
    mid = MR._store.send("gm", OTHER, "message", subject="s", body="a real body", priority="medium")
    MR.main()
    assert MR._injected == []
    assert MR._store.get(mid)["status"] == "pending"


def test_a_missing_helper_is_a_failed_wake_not_a_crash(MR, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_RESUME_HELPER", str(MR._data / "nope.py"))
    _park(MR)
    mid = MR._store.send("gm", SEAT, "message", subject="s", body="a real body", priority="high")
    assert MR.main() is True
    assert MR._store.get(mid)["status"] == "pending"
    assert len(MR._pages) == 1 and "helper missing" in MR._pages[0][2]


def test_a_parked_wake_never_stalls_mail_to_another_seat(MR, monkeypatch):
    monkeypatch.setenv("STUB_RESUME_S", "3.0")
    _park(MR)
    a = MR._store.send("gm", SEAT, "message", subject="wake", body="a real body", priority="critical")
    b = MR._store.send("gm", OTHER, "message", subject="other", body="a real body", priority="high")
    t0 = time.monotonic()
    MR.main()
    assert [s for s, _ in MR._injected] == [OTHER, SEAT]    # the awake seat first, while the wake runs
    assert MR._inject_at[0] - t0 < 2.0, "mail to an awake seat waited on the parked seat's wake"
    assert MR._store.get(a)["status"] != "pending" and MR._store.get(b)["status"] != "pending"


def test_not_parked_and_no_session_is_a_dead_seat_not_an_alarm(MR):
    (MR._data / "helper-mode").write_text("gone")
    _park(MR)
    seen = []
    MR.handle_no_delivery = lambda msg, agent, reason, *a, **k: seen.append((msg["id"], reason))
    mid = MR._store.send("gm", SEAT, "message", subject="s", body="a real body", priority="high")
    MR.main()
    assert MR._pages == []
    assert MR._injected == []
    assert MR._store.get(mid)["status"] == "pending"
    assert seen == [(mid, "no-live-head")]                  # the normal dead-seat path took it


def test_the_live_gate_literal_is_in_the_router_source():
    assert "MEMORY_CEILING_RESUME_V1 = True" in (HERE / "message-router.py").read_text()


def _record(root, **kw):
    import parked_resume
    parked_resume._write_json(parked_resume._state_path(root), {"root": root, "msg_id": "old", **kw})


@pytest.mark.parametrize("kind", [dict(ok=True, rc=0), dict(ok=False, rc=2)])
def test_a_finished_record_from_an_earlier_park_never_blocks_a_new_wake(MR, kind):
    """A record left from a park the seat came back from (taken by a path that did not end it) is stale
    the moment a parked file exists and the seat is not live: a fresh wake starts."""
    _record(SEAT, started_ts=time.time() - 900, finished_ts=time.time() - 890, done=True, pid=1, **kind)
    _park(MR)
    mid = MR._store.send("gm", SEAT, "message", subject="s", body="a real body", priority="high")
    MR.main()
    assert len(_calls(MR)) == 1
    assert MR._injected == [(SEAT, f"[MSG] {mid}")]


def test_an_empty_notification_never_wakes_a_parked_seat(MR):
    _park(MR)
    mid = MR._store.send("gm", SEAT, "message", subject="", body="", priority="high")
    MR.main()
    assert _calls(MR) == [] and MR._injected == []
    assert MR._store.get(mid)["status"] == "pending"


def test_a_new_park_after_a_failure_is_not_held_by_the_old_backoff(MR):
    (MR._data / "helper-mode").write_text("fail")
    _park(MR)
    MR._store.send("gm", SEAT, "message", subject="s", body="a real body", priority="high")
    MR.main()
    assert len(_calls(MR)) == 1
    time.sleep(0.05)
    _park(MR)                                         # the ceiling rewrote the parked file: a new park
    (MR._data / "helper-mode").write_text("ok")
    MR.main()
    assert len(_calls(MR)) == 2
    assert [s for s, _ in MR._injected] == [SEAT]


def test_a_failure_that_ends_after_its_pass_still_pages_gm_on_the_next(MR, monkeypatch):
    monkeypatch.setattr(MR.parked_resume, "WAKE_WAIT_S", 0.5)
    (MR._data / "helper-mode").write_text("slowfail")
    _park(MR)
    MR._store.send("gm", SEAT, "message", subject="s", body="a real body", priority="high")
    MR.main()
    assert MR._pages == []
    _settle(MR)
    MR.main()
    assert len(MR._pages) == 1                        # paged now, not after the 300 s backoff
    assert len(_calls(MR)) == 1                       # and no new wake while backing off
    MR.main()
    assert len(MR._pages) == 1


def test_a_pass_never_waits_on_a_wake_an_earlier_pass_started(MR, monkeypatch):
    monkeypatch.setattr(MR.parked_resume, "WAKE_WAIT_S", 2.0)
    (MR._data / "helper-mode").write_text("slow")
    _park(MR)
    MR._store.send("gm", SEAT, "message", subject="s", body="a real body", priority="high")
    MR.main()                                         # starts the wake, waits 2 s of its 3 s
    t0 = time.monotonic()
    MR.main()
    assert time.monotonic() - t0 < 1.0
    assert len(_calls(MR)) == 1


def test_root_candidates_cover_alias_sessions_and_lineage():
    import parked_resume
    got = parked_resume.root_candidates("dev-x-g4", "dev-y-g9", {"dev-x-g4": {"lineage_root": "dev-x"}})
    assert {"dev-x-g4", "dev-x", "dev-y-g9", "dev-y"} <= got
    assert parked_resume.root_candidates("../x", None, {}) == set()


def test_a_delivery_to_an_alias_session_ends_the_roots_episode(MR, monkeypatch):
    import parked_resume
    assert parked_resume.should_alarm(SEAT)
    (MR._data / f"up-{SEAT}-g3").touch()
    monkeypatch.setattr(MR, "resolve_delivery_target",
                        lambda agent, sessions, meta: (f"{SEAT}-g3", None, "direct-live"))
    MR._store.send("gm", SEAT, "message", subject="s", body="a real body", priority="high")
    MR.main()
    assert [s for s, _ in MR._injected] == [f"{SEAT}-g3"]
    assert not parked_resume.alarm_open(SEAT)
