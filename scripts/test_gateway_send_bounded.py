"""A send into a pane never waits on the in-process send lock without a limit (gm msg_d7779899, the gateway half of
send confirm).

Shaw's reply to a working seat came back "Couldn't confirm the agent got it": the chat gives up at 15 s, and a pane
send could pass that under load: the pane lock (up to 8 s), then the in-process send lock with NO timeout (held by a
/agent-key, /agent-suggest or menu-walk burst on the same pane), then the submit witness. Here the send lock is waited
for at most SEND_LOCK_WAIT_S; past it the answer is busy (a person's send is HELD for the boundary, never refused)
and nothing is typed.

tmux and the detector are stubbed (the harness of test_gateway_person_instant).
"""
import threading
import time

import pytest

import scripts.watch_gateway as G
from test_gateway_person_instant import IDLE_PANE, _Tmux, _Det, _typed  # noqa: F401


@pytest.fixture(autouse=True)
def _everything_under_tmp(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "orch"))
    monkeypatch.setenv("WATCH_GATEWAY_INJECT_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setenv("PANE_LOCK_DIR", str(tmp_path / "locks"))


#: A rating prompt on screen: the send dismisses it under the send lock before anything else.
RATING_PANE = "How's the CLI experience so far? [0] Skip\n❯ \n"


def _stub(monkeypatch, state, captures):
    t = _Tmux(captures)
    monkeypatch.setattr(G, "_tmux", t)
    monkeypatch.setattr(G, "INJECT_INGEST_WAIT_S", 0.0)
    monkeypatch.setattr(G, "_agent_status", lambda: _Det(state, "claude"))
    import time as _t
    monkeypatch.setattr(_t, "sleep", lambda s: None)
    return t


def _send_behind_a_held_lock(session):
    """verified_inject on a pane whose send lock another thread holds: (result, seconds it took)."""
    lk = G._session_send_lock(session)
    assert lk.acquire(timeout=1)
    out = {}
    worker = threading.Thread(target=lambda: out.update(r=G.verified_inject(session, "hello there")), daemon=True)
    try:
        t0 = time.monotonic()
        worker.start()
        worker.join(5)
        took = time.monotonic() - t0
        assert not worker.is_alive(), "the send waited on the session lock with no limit"
    finally:
        lk.release()
        worker.join(5)
    return out["r"], took


@pytest.mark.parametrize("first_screen", [IDLE_PANE, RATING_PANE], ids=["main-burst", "rating-dismiss"])
def test_a_send_behind_a_held_send_lock_answers_busy_within_the_wait_and_types_nothing(monkeypatch, first_screen):
    t = _stub(monkeypatch, "idle", [first_screen, IDLE_PANE, IDLE_PANE])
    monkeypatch.setattr(G, "SEND_LOCK_WAIT_S", 0.2, raising=False)
    (ok, info), took = _send_behind_a_held_lock("seat-held-" + str(len(first_screen)))
    assert not ok and info["reason"] == "busy" and info["state"] == "busy", info
    assert "another send" in info["activity"], info
    assert not _typed(t), "typed while another send held the pane"
    assert not any(c[0] == "send-keys" for c in t.calls), "a key went in while another send held the pane"
    assert took < 2, took


def test_a_persons_send_behind_the_lock_is_HELD_not_refused(monkeypatch):
    """The busy answer must read as another typer's burst (it ends in seconds): the /agent-message handler holds a
    person's words for the boundary instead of answering 409 (review #768 r1: state 'idle' gave 409)."""
    _stub(monkeypatch, "idle", [IDLE_PANE, IDLE_PANE])
    monkeypatch.setattr(G, "SEND_LOCK_WAIT_S", 0.2, raising=False)
    (ok, info), _ = _send_behind_a_held_lock("seat-held-person")
    assert not ok
    assert G._person_hold_class(info) == "pane_lock", info


def test_the_send_lock_is_free_again_after_a_send(monkeypatch):
    _stub(monkeypatch, "idle", [IDLE_PANE, IDLE_PANE])
    ok, info = G.verified_inject("seat-free", "hello there")
    assert ok, info
    lk = G._session_send_lock("seat-free")
    assert lk.acquire(blocking=False), "the send left its lock held"
    lk.release()


def test_a_send_waits_for_a_lock_that_frees_inside_the_limit(monkeypatch):
    t = _stub(monkeypatch, "idle", [IDLE_PANE, IDLE_PANE])
    monkeypatch.setattr(G, "SEND_LOCK_WAIT_S", 3.0, raising=False)
    lk = G._session_send_lock("seat-brief")
    assert lk.acquire(timeout=1)
    threading.Timer(0.3, lk.release).start()
    ok, info = G.verified_inject("seat-brief", "hello there")
    assert ok, info
    assert _typed(t)


@pytest.mark.parametrize("raw,want", [(None, 2.0), ("abc", 2.0), ("nan", 2.0), ("0", 0.1), ("-3", 0.1), ("1.5", 1.5),
                                      ("99", "cap")])
def test_the_send_lock_wait_env_var_never_stops_the_boot(raw, want):
    got = G._send_lock_wait_s(raw)
    assert got == (G.PANE_LOCK_WAIT_S if want == "cap" else want)
