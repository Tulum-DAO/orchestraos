"""A send into a pane is BOUNDED (gm msg_d7779899, the gateway half of send confirm).

Shaw's reply to a working seat came back "Couldn't confirm the agent got it": the chat gives up at 15 s, and a pane
send could pass that under load: the pane lock (up to 8 s), then the in-process send lock with NO timeout, then fixed
sleeps after Enter (2.5 s, then 2.0 s) whatever the screen said. Here:
- the send lock is waited for at most SEND_LOCK_WAIT_S; past it the answer is busy and nothing is typed;
- the submit witness LOOKS every SUBMIT_POLL_S up to the same 2.5 s / 2.0 s and answers at the first look that shows
  our text gone from a composer on screen. A look with no composer on screen (a redraw, a menu) is not a witness
  before the last look; the last look reads exactly as the single look did before.

tmux and the detector are stubbed (the harness of test_gateway_person_instant).
"""
import threading
import time

import pytest

import scripts.watch_gateway as G
from test_gateway_person_instant import IDLE_PANE, _Tmux, _Det, _typed, _captures  # noqa: F401


@pytest.fixture(autouse=True)
def _everything_under_tmp(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "orch"))
    monkeypatch.setenv("WATCH_GATEWAY_INJECT_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setenv("PANE_LOCK_DIR", str(tmp_path / "locks"))


#: Our words still in the live composer after Enter (the CLI did not take them yet).
OURS_PANE = "some output\n❯ hello there\n"
#: A look mid-redraw: output, no prompt line anywhere.
NO_PROMPT_PANE = "some output\nmore output\n"


def _stub(monkeypatch, state, captures):
    t = _Tmux(captures)
    monkeypatch.setattr(G, "_tmux", t)
    monkeypatch.setattr(G, "INJECT_INGEST_WAIT_S", 0.0)
    monkeypatch.setattr(G, "_agent_status", lambda: _Det(state, "claude"))
    slept = []
    import time as _t
    monkeypatch.setattr(_t, "sleep", lambda s: slept.append(s))
    return t, slept


def _enters(t):
    return sum(1 for c in t.calls if c[0] == "send-keys" and c[-1] == "Enter")


def test_a_send_behind_a_held_send_lock_answers_busy_within_the_wait_and_types_nothing(monkeypatch):
    t, _ = _stub(monkeypatch, "idle", [IDLE_PANE, IDLE_PANE])
    monkeypatch.setattr(G, "SEND_LOCK_WAIT_S", 0.2, raising=False)
    lk = G._session_send_lock("seat-held")
    assert lk.acquire(timeout=1)
    out = {}
    worker = threading.Thread(target=lambda: out.update(r=G.verified_inject("seat-held", "hello there")), daemon=True)
    try:
        t0 = time.monotonic()
        worker.start()
        worker.join(5)
        took = time.monotonic() - t0
        assert not worker.is_alive(), "the send waited on the session lock with no limit"
    finally:
        lk.release()
        worker.join(5)
    ok, info = out["r"]
    assert not ok and info["reason"] == "busy", info
    assert "another send" in info["activity"], info
    assert not _typed(t), "typed while another send held the pane"
    assert took < 2, took


def test_the_send_lock_is_free_again_after_a_busy_answer_and_after_a_send(monkeypatch):
    _stub(monkeypatch, "idle", [IDLE_PANE, IDLE_PANE])
    ok, info = G.verified_inject("seat-free", "hello there")
    assert ok, info
    lk = G._session_send_lock("seat-free")
    assert lk.acquire(blocking=False), "the send left its lock held"
    lk.release()


def test_the_witness_answers_at_the_first_look_that_shows_the_text_gone(monkeypatch):
    # pre-capture idle, then the first look after Enter: our words left the composer
    t, slept = _stub(monkeypatch, "idle", [IDLE_PANE, IDLE_PANE])
    ok, info = G.verified_inject("seat-fast", "hello there")
    assert ok and info["attempts"] == 1, info
    after_enter = slept[slept.index(G.INJECT_INGEST_WAIT_S) + 1:] if G.INJECT_INGEST_WAIT_S in slept else slept
    assert sum(after_enter) == pytest.approx(G.SUBMIT_POLL_S), slept
    assert _enters(t) == 1 and _captures(t) == 2


def test_a_look_with_no_composer_on_screen_is_not_read_as_submitted(monkeypatch):
    # first look mid-redraw (no prompt line), then our words are still in the box for the rest of attempt 1:
    # the second Enter goes in, and its first look shows them gone.
    looks = int(round(G.ENTER_CHECK_WAIT_S[0] / G.SUBMIT_POLL_S))
    t, slept = _stub(monkeypatch, "idle", [IDLE_PANE, NO_PROMPT_PANE] + [OURS_PANE] * (looks - 1) + [IDLE_PANE])
    ok, info = G.verified_inject("seat-redraw", "hello there")
    assert ok and info["attempts"] == 2, info
    assert _enters(t) == 2


def test_a_last_look_still_reads_as_the_single_look_did(monkeypatch):
    # every look of attempt 1 shows no prompt line: the last one is read by the old rule (no text in a composer)
    looks = int(round(G.ENTER_CHECK_WAIT_S[0] / G.SUBMIT_POLL_S))
    t, _ = _stub(monkeypatch, "idle", [IDLE_PANE] + [NO_PROMPT_PANE] * looks)
    ok, info = G.verified_inject("seat-last", "hello there")
    assert ok and info["attempts"] == 1, info
    assert _captures(t) == 1 + looks


def test_words_that_never_leave_the_box_wait_the_full_witness_and_are_handed_back(monkeypatch):
    t, slept = _stub(monkeypatch, "idle", [IDLE_PANE] + [OURS_PANE] * 40)
    monkeypatch.setattr(G, "_client_attached", lambda s: False)
    ok, info = G.verified_inject("seat-stuck", "hello there")
    assert not ok and info["reason"] == "unverified_submit", info
    assert _enters(t) == 2
    # the witness still waits its full budget, in looks, before it gives up
    assert sum(slept) == pytest.approx(G.INJECT_INGEST_WAIT_S + sum(G.ENTER_CHECK_WAIT_S) + G.CLEAR_WAIT_S), slept
    assert len(slept) == 1 + len(G._submit_poll_steps(G.ENTER_CHECK_WAIT_S[0])) \
        + len(G._submit_poll_steps(G.ENTER_CHECK_WAIT_S[1])) + 1, slept


@pytest.mark.parametrize("wait", [2.5, 2.0, 0.5, 0.3, 1.1])
def test_the_poll_steps_add_up_to_the_wait(wait):
    steps = G._submit_poll_steps(wait)
    assert sum(steps) == pytest.approx(wait) and all(0 < s <= G.SUBMIT_POLL_S + 1e-9 for s in steps), steps


@pytest.mark.parametrize("raw,want", [(None, 2.0), ("abc", 2.0), ("nan", 2.0), ("0", 0.1), ("-3", 0.1), ("1.5", 1.5),
                                      ("99", "cap")])
def test_the_send_lock_wait_env_var_never_stops_the_boot(raw, want):
    got = G._send_lock_wait_s(raw)
    assert got == (G.PANE_LOCK_WAIT_S if want == "cap" else want)
