"""A router pass does not wait for one seat to start working before typing into the next.

confirm_processing() polls a pane for up to 20 s (3 s at the least). It used to run inline after
every delivery, so a pass delivered one message about every 6 s and the 14th seat in a burst waited
80 s. It now runs on a small pool: the pass moves to the next seat at once, and still waits for
every confirm before it ends, so ACKNOWLEDGED is logged and stamped exactly as before.

Real main() on a temp store; every pane/tmux read is a stub. Nothing touches tmux or live state."""
import importlib.util
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (str(ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)
from test_msg_store_kick_on_send import SCHEMA  # noqa: E402


@pytest.fixture
def MR(monkeypatch, tmp_path):
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    monkeypatch.setenv("ORCHESTRA_DIR", str(data))
    monkeypatch.setenv("ORCH_DIR", str(data))
    monkeypatch.setenv("MSG_STORE_NO_KICK", "1")
    monkeypatch.delenv("TMUX_PANE", raising=False)
    spec = importlib.util.spec_from_file_location("mr_async_confirm", HERE / "message-router.py")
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
    for name, fn in dict(
            load_env_telegram=lambda: None, live_sessions=lambda: {"s1", "s2"},
            session_info=lambda: {"s1": (0, 1e9), "s2": (0, 1e9)}, client_presence=lambda: {},
            load_agent_meta=lambda: {},
            resolve_delivery_target=lambda agent, sessions, meta: (agent, None, "direct"),
            agent_for_session=lambda session, meta: session,
            is_service_target=lambda agent, cache=None: False,
            headless_seat_for=lambda session, runtime=None: None,
            cleanup_stuck_injection=lambda *a, **k: None, submit_stuck_bot_nudge=lambda *a, **k: None,
            agent_is_idle=lambda session, runtime="claude": True, is_digest_session=lambda s: False,
            injection_text=lambda msg, store: f"[MSG] {msg['id']}", telegram=lambda t: None,
            capture_text=lambda session: f"pane of {session} after submit",
            log=lambda msg: m._lines.append(msg)).items():
        monkeypatch.setattr(m, name, fn)
    monkeypatch.setattr(m.pane_reachability, "note_recovered", lambda s: None)
    m._lines = []
    m._store = store
    return m


def test_the_second_seat_is_typed_into_before_the_first_seat_confirms(MR, monkeypatch):
    a = MR._store.send("gm", "s1", "message", subject="one", body="a real body", priority="high")
    b = MR._store.send("gm", "s2", "message", subject="two", body="a real body", priority="high")
    injected, release = [], threading.Event()
    monkeypatch.setattr(MR, "inject", lambda session, text, runtime="claude", **kw:
                        injected.append(session) or "submitted")

    def slow_confirm(session, timeout=20, base_text=None):
        assert release.wait(10), "confirm was never released"
        return True
    monkeypatch.setattr(MR, "confirm_processing", slow_confirm)

    t = threading.Thread(target=MR.main, daemon=True)
    t.start()
    deadline = threading.Event()
    for _ in range(100):                          # up to 5 s for both injects
        if len(injected) == 2:
            break
        deadline.wait(0.05)
    both_before_any_confirm = sorted(injected) == ["s1", "s2"]
    release.set()
    t.join(15)
    assert not t.is_alive()
    assert both_before_any_confirm, f"pass waited on a confirm; injected={injected}"
    # The pass still waited for both confirms before it ended: both rows are acknowledged.
    assert MR._store.get(a)["status"] == "acknowledged"
    assert MR._store.get(b)["status"] == "acknowledged"
    assert sum("ACKNOWLEDGED" in ln for ln in MR._lines) == 2


def test_no_processing_signal_still_leaves_the_row_delivered(MR, monkeypatch):
    a = MR._store.send("gm", "s1", "message", subject="one", body="a real body", priority="high")
    monkeypatch.setattr(MR, "inject", lambda session, text, runtime="claude", **kw: "submitted")
    monkeypatch.setattr(MR, "confirm_processing", lambda session, timeout=20, base_text=None: False)
    MR.main()
    assert MR._store.get(a)["status"] == "delivered"
    assert any("no processing signal" in ln for ln in MR._lines)


def test_a_confirm_that_raises_never_breaks_the_pass(MR, monkeypatch):
    a = MR._store.send("gm", "s1", "message", subject="one", body="a real body", priority="high")
    monkeypatch.setattr(MR, "inject", lambda session, text, runtime="claude", **kw: "submitted")

    def boom(session, timeout=20, base_text=None):
        raise RuntimeError("tmux gone")
    monkeypatch.setattr(MR, "confirm_processing", boom)
    assert MR.main() is True
    assert MR._store.get(a)["status"] == "delivered"


def test_the_confirm_compares_against_the_pane_right_after_the_submit(MR, monkeypatch):
    a = MR._store.send("gm", "s1", "message", subject="one", body="a real body", priority="high")
    monkeypatch.setattr(MR, "inject", lambda session, text, runtime="claude", **kw: "submitted")
    seen = []
    monkeypatch.setattr(MR, "confirm_processing",
                        lambda session, timeout=20, base_text=None: seen.append(base_text) or True)
    MR.main()
    assert seen == ["pane of s1 after submit"]
