"""Own words on a live menu are typed under BOTH send locks (r64 review, avatar-escape-dev msg_c3c51ddc).

menu_resume_free_text presses the write-in digit, types the words, then Enter. It took neither the cross-process pane
lock nor the in-process send lock, unlike verified_inject and the /agent-key digit path, so another typer (the router,
a second answer, a key burst) could land between the digit and the words. r64 makes it the main single-choice words
path. Now: pane busy -> busy with nothing pressed (/agent-key answers 409 busy, not 502); a send lock held by another
thread is waited out before the first key.
"""
import asyncio
import json
import threading

import pytest

import pane_lock
import scripts.watch_gateway as G
from test_approval_resume_menu import G as GT, _PM, _transport_env   # GT: the module object _transport_env patches
from test_agent_key_checkbox_digit import SESSION, SINGLE, _Req, screen  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def _locks_under_tmp(tmp_path, monkeypatch):
    monkeypatch.setenv("PANE_LOCK_DIR", str(tmp_path / "locks"))


def test_a_busy_pane_answers_busy_and_presses_nothing(monkeypatch):
    fake = _transport_env(monkeypatch, [{"state": "idle", "pending_menu": _PM}, {"state": "idle"}])
    monkeypatch.setattr(GT, "PANE_LOCK_WAIT_S", 0.2)
    with pane_lock.pane_lock("acme-dev", wait_s=1):              # another typer (another process) holds the pane
        ok, info = GT.menu_resume_free_text("acme-dev", "3", "typed body", expect_question="Which color?")
    assert not ok and info["reason"] == "busy" and info["phase"] == 0, info
    assert not any(c[0] == "send-keys" for c in fake.calls), "a key reached a pane another typer holds"


def test_no_key_goes_in_while_another_thread_holds_the_send_lock(monkeypatch):
    fake = _transport_env(monkeypatch, [{"state": "idle", "pending_menu": _PM}, {"state": "idle"}])
    lk = GT._session_send_lock("acme-dev")
    released = threading.Event()
    keys_while_held = []
    real = GT._tmux

    def watch(*a, **k):
        if a and a[0] == "send-keys" and not released.is_set():
            keys_while_held.append(a)
        return real(*a, **k)
    monkeypatch.setattr(GT, "_tmux", watch)
    assert lk.acquire(timeout=1)
    out = {}
    worker = threading.Thread(target=lambda: out.update(r=GT.menu_resume_free_text(
        "acme-dev", "3", "typed body", expect_question="Which color?")), daemon=True)
    worker.start()
    worker.join(0.3)
    assert worker.is_alive(), "the answer did not wait for the send lock"
    released.set()
    lk.release()
    worker.join(5)
    ok, info = out["r"]
    assert ok, info
    assert keys_while_held == [], keys_while_held
    sk = [c for c in fake.calls if c[0] == "send-keys"]
    assert [c[-1] for c in sk] == ["3", "typed body", "Enter"]


def test_both_locks_are_free_after_an_answer(monkeypatch):
    _transport_env(monkeypatch, [{"state": "idle", "pending_menu": _PM}, {"state": "idle"}])
    ok, _ = GT.menu_resume_free_text("acme-dev", "3", "typed body", expect_question="Which color?")
    assert ok
    assert GT._session_send_lock("acme-dev").acquire(blocking=False)
    GT._session_send_lock("acme-dev").release()
    with pane_lock.pane_lock("acme-dev", wait_s=0):
        pass


def test_agent_key_words_on_a_busy_pane_is_409_busy_not_502(screen, monkeypatch):
    screen["menu"] = SINGLE
    monkeypatch.setattr(G, "menu_resume_free_text", lambda *a: (False, {"reason": "busy", "phase": 0}))
    resp = asyncio.run(G.handle_agent_key(_Req({"session": SESSION, "confirm": True, "key": "3",
                                                 "text": "only the VM images"})))
    body = json.loads(resp.text)
    assert resp.status == 409 and body["reason"] == "busy", (resp.status, body)
    assert "nothing was sent" in body["error"]


@pytest.mark.parametrize("words", [None, "", "   ", "\x1c\x1d", "\x85", "\x1f \x1e"])
def test_a_write_in_option_without_words_presses_nothing(screen, words):
    """Words that strip to nothing must not fall through to the digit path: the write-in digit alone opens an empty
    text field and strands it in the pane (avatar-escape-dev msg_e66160d9)."""
    screen["menu"] = SINGLE
    payload = {"session": SESSION, "confirm": True, "key": "3"}
    if words is not None:
        payload["text"] = words
    resp = asyncio.run(G.handle_agent_key(_Req(payload)))
    body = json.loads(resp.text)
    assert resp.status == 400 and body["reason"] == "words_required", (resp.status, body)
    assert screen["sent"] == [] and screen["free_text"] == [], "a key reached the pane"


def test_a_plain_option_on_the_same_menu_still_answers(screen):
    screen["menu"] = SINGLE
    resp = asyncio.run(G.handle_agent_key(_Req({"session": SESSION, "confirm": True, "key": "2"})))
    assert resp.status == 200, resp.text


def test_a_busy_pane_leaves_a_ledger_answer_for_the_next_beat(tmp_path, monkeypatch):
    """approval_resume (an answered own-words card, fired by the answer or the watchdog beat): busy means nothing was
    pressed, so the row stays answered with no real attempt counted. mark_resume_failed is terminal and lost the
    words (review #772 r1 BLOCK); counting the attempt delayed the retry 5 min and escalated after 3 (r2)."""
    import approval_resume
    from test_approval_resume_menu import _FakeTransport, _mk_menu_row
    from approval_schema import ApprovalStore
    store = ApprovalStore(db_path=str(tmp_path / "t.db"))
    store.migrate()
    rid = _mk_menu_row(store, option_n="3", answer_text="use the blue variant")
    t = _FakeTransport(text_result=(False, {"reason": "busy", "phase": 0}))
    monkeypatch.setattr(approval_resume, "_menu_transport", lambda: t)
    monkeypatch.setattr(approval_resume, "_session_is_live", lambda session, live_fn=None: True)
    approval_resume.fire_resume(store.get(rid), store)
    row = store.get(rid)
    assert t.text_calls, "the words were not tried"
    assert row["status"] == "answered", row["status"]
    assert not row.get("resume_error"), row.get("resume_error")
    assert row["resume_attempts"] == 0 and not row.get("resumed_at"), "a busy pane counted as a real attempt"
    assert row.get("last_attempt_at"), "the retry is not throttle-stamped"


def test_the_watchdog_retries_a_busy_answer_on_its_next_beat_and_delivers_it(tmp_path, monkeypatch):
    import approval_resume
    from datetime import datetime, timedelta, timezone
    from test_approval_resume_menu import _FakeTransport, _mk_menu_row
    from approval_schema import ApprovalStore
    store = ApprovalStore(db_path=str(tmp_path / "t.db"))
    store.migrate()
    rid = _mk_menu_row(store, option_n="3", answer_text="use the blue variant")
    t = _FakeTransport(text_result=(False, {"reason": "busy", "phase": 0}))
    monkeypatch.setattr(approval_resume, "_menu_transport", lambda: t)
    monkeypatch.setattr(approval_resume, "_session_is_live", lambda session, live_fn=None: True)
    monkeypatch.setattr(approval_resume, "escalate", lambda *a, **k: pytest.fail("escalated a busy pane"))
    approval_resume.fire_resume(store.get(rid), store)                 # the answer's own fire: busy
    for _ in range(4):                                                 # four more beats of a busy pane
        past = (datetime.now(timezone.utc) - timedelta(seconds=approval_resume.WATCHDOG_RETRY_BEAT_SECONDS + 5))
        c = store._conn(); c.execute("UPDATE approval_requests SET last_attempt_at=? WHERE id=?",
                                     [past.isoformat(), rid]); c.commit(); c.close()
        approval_resume.watchdog(store)
    assert len(t.text_calls) == 5, "a beat skipped the retry"
    assert store.get(rid)["status"] == "answered" and store.get(rid)["resume_attempts"] == 0
    t._text_result = (True, {})                                        # the pane frees up
    past = (datetime.now(timezone.utc) - timedelta(seconds=approval_resume.WATCHDOG_RETRY_BEAT_SECONDS + 5))
    c = store._conn(); c.execute("UPDATE approval_requests SET last_attempt_at=? WHERE id=?",
                                 [past.isoformat(), rid]); c.commit(); c.close()
    approval_resume.watchdog(store)
    assert store.get(rid)["status"] == "resumed", "the words were never delivered once the pane freed"


def test_a_busy_pane_is_answered_without_waiting_on_the_send_lock(monkeypatch):
    """The pane lock is checked first: a busy pane answers busy at once even while another thread holds the
    in-process send lock (review #772 LOW: the wait used to come before the pane check)."""
    _transport_env(monkeypatch, [{"state": "idle", "pending_menu": _PM}, {"state": "idle"}])
    monkeypatch.setattr(GT, "PANE_LOCK_WAIT_S", 0.2)
    lk = GT._session_send_lock("acme-dev")
    assert lk.acquire(timeout=1)
    out = {}
    try:
        with pane_lock.pane_lock("acme-dev", wait_s=1):
            worker = threading.Thread(target=lambda: out.update(r=GT.menu_resume_free_text(
                "acme-dev", "3", "typed body", expect_question="Which color?")), daemon=True)
            worker.start()
            worker.join(3)
            assert not worker.is_alive(), "a busy pane waited on the in-process send lock"
    finally:
        lk.release()
    ok, info = out["r"]
    assert not ok and info["reason"] == "busy", info
