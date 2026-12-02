"""D2 permission notify backstop (DEC-1786758700 + the operator 2-push amendment 2026-08-15).

MAX 2 pushes per op_key: #1 when a permission prompt persists >60s, #2 at the
next 08:00 ET if the SAME op_key is still stuck overnight, then SILENCE forever.
Durable per-op_key state survives cron restarts. Dedup RESETS when the prompt
clears (op_key-collision fix: a fresh same-shaped prompt is push-eligible again).
All time/scan/send injected — no real tmux, no real network.
"""
import os, sys, json, time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import pytest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import approval_notify as N

ET = ZoneInfo("America/New_York")


_REAL_PERM_PUSH = N._perm_direct_push


@pytest.fixture(autouse=True)
def _no_real_push(monkeypatch):
    """The backstop's default APNs call never runs in a test (r1 LOW): a test that wants it passes apns=."""
    monkeypatch.setattr(N, "_perm_direct_push", lambda *a: False)
    monkeypatch.setattr(N, "_perm_already_pushed", lambda op_key: False)
    monkeypatch.setattr(N.notify_policy, "decision", lambda event, agent, *a, **k: N.notify_policy.OK)

def _epoch(y, m, d, hh, mm, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=ET).timestamp()

@pytest.fixture
def statef(tmp_path):
    return str(tmp_path / "perm-notify.json")

def _run(now, present, statef, sent):
    return N.permission_backstop(
        now=now, state_path=statef,
        scan=lambda: present,
        send=lambda agent, q, kind: sent.append((agent, kind)))

PROMPT = {"menu:red-team:abc": {"agent": "red-team", "question": "Do you want to proceed?"}}


def test_no_push_before_60s(statef):
    sent = []
    t0 = _epoch(2026, 8, 15, 14, 0, 0)          # afternoon ET
    _run(t0, PROMPT, statef, sent)               # first sighting
    _run(t0 + 59, PROMPT, statef, sent)          # 59s later
    assert sent == []

def test_push1_after_60s(statef):
    sent = []
    t0 = _epoch(2026, 8, 15, 14, 0, 0)
    _run(t0, PROMPT, statef, sent)
    _run(t0 + 61, PROMPT, statef, sent)
    assert sent == [("red-team", "stuck")]

def test_push1_only_once_while_present(statef):
    sent = []
    t0 = _epoch(2026, 8, 15, 14, 0, 0)
    _run(t0, PROMPT, statef, sent)
    _run(t0 + 61, PROMPT, statef, sent)
    _run(t0 + 120, PROMPT, statef, sent)         # still stuck, same afternoon
    _run(t0 + 3600, PROMPT, statef, sent)
    assert sent == [("red-team", "stuck")]       # no re-nag

def test_push2_next_morning_overnight_stuck(statef):
    sent = []
    t_pm = _epoch(2026, 8, 15, 23, 0, 0)         # 11pm ET, prompt appears
    _run(t_pm, PROMPT, statef, sent)
    _run(t_pm + 61, PROMPT, statef, sent)        # push1 ~11:01pm
    assert sent == [("red-team", "stuck")]
    t_am = _epoch(2026, 8, 16, 8, 0, 30)         # next day 08:00 ET, still stuck
    _run(t_am, PROMPT, statef, sent)
    assert sent == [("red-team", "stuck"), ("red-team", "overnight")]

def test_ceiling_2_then_silence(statef):
    sent = []
    t_pm = _epoch(2026, 8, 15, 23, 0, 0)
    _run(t_pm, PROMPT, statef, sent)
    _run(t_pm + 61, PROMPT, statef, sent)        # push1
    _run(_epoch(2026, 8, 16, 8, 0, 30), PROMPT, statef, sent)   # push2
    _run(_epoch(2026, 8, 16, 8, 1, 0), PROMPT, statef, sent)    # same morning, later
    _run(_epoch(2026, 8, 17, 8, 0, 30), PROMPT, statef, sent)   # NEXT morning
    assert sent == [("red-team", "stuck"), ("red-team", "overnight")]   # never a 3rd

def test_no_overnight_push_for_daytime_prompt(statef):
    # a prompt that appears AFTER 08:00 gets push1 but no same-day "overnight"
    # re-surface (push1_at is after today's 08:00 -> waits until tomorrow).
    sent = []
    t = _epoch(2026, 8, 16, 9, 0, 0)             # 9am, after 08:00
    _run(t, PROMPT, statef, sent)
    _run(t + 61, PROMPT, statef, sent)           # push1 ~9:01am
    _run(_epoch(2026, 8, 16, 12, 0, 0), PROMPT, statef, sent)   # noon same day
    assert sent == [("red-team", "stuck")]       # no overnight push same day

def test_dedup_resets_when_prompt_clears(statef):
    # op_key-collision fix: prompt clears (answered), a FRESH same-op_key prompt
    # later must be push-eligible again (not permanently silenced).
    sent = []
    t0 = _epoch(2026, 8, 15, 14, 0, 0)
    _run(t0, PROMPT, statef, sent)
    _run(t0 + 61, PROMPT, statef, sent)          # push1 fired
    _run(t0 + 120, {}, statef, sent)             # prompt CLEARED (answered/vanished)
    # state for this op_key must be dropped
    assert json.load(open(statef)) == {}
    # a fresh prompt of the same shape reappears later
    t1 = t0 + 5000
    _run(t1, PROMPT, statef, sent)               # new first_seen
    _run(t1 + 61, PROMPT, statef, sent)          # push1 AGAIN (correct)
    assert sent == [("red-team", "stuck"), ("red-team", "stuck")]

def test_state_is_durable_across_calls(statef):
    # push1 recorded in one "process", a fresh load must not re-push.
    sent = []
    t0 = _epoch(2026, 8, 15, 14, 0, 0)
    _run(t0, PROMPT, statef, sent)
    _run(t0 + 61, PROMPT, statef, sent)          # push1
    # simulate cron restart: brand-new call reads the file
    N.permission_backstop(now=t0 + 200, state_path=statef,
                          scan=lambda: PROMPT,
                          send=lambda a, q, k: sent.append((a, k)))
    assert sent == [("red-team", "stuck")]       # durable: no double push1

def test_scan_failure_is_fail_open(statef):
    # a scan that raises must not crash the beat (returns [], no state churn).
    def _boom(): raise RuntimeError("tmux down")
    out = N.permission_backstop(now=time.time(), state_path=statef,
                                scan=_boom, send=lambda a, q, k: None)
    assert out == []


# ---- DEC-1786771513: instance-keyed op_key = both consecutive prompts notify ----
def test_consecutive_instances_both_notify(statef):
    # THE NAMED REGRESSION (D2 half): prompt #1 (op_key :1) and prompt #2 (op_key
    # :2, distinct instance) EACH get their own push — #2 is NOT suppressed as a
    # dup of #1. This is what the instance-keyed op_key buys.
    sent = []
    t0 = _epoch(2026, 8, 15, 14, 0, 0)
    P1 = {"menu:red-team:abc:1": {"agent": "red-team", "question": "Do you want to proceed?"}}
    P2 = {"menu:red-team:abc:2": {"agent": "red-team", "question": "Do you want to proceed?"}}
    _run(t0, P1, statef, sent)
    _run(t0 + 61, P1, statef, sent)              # push1 for instance 1
    _run(t0 + 62, {}, statef, sent)              # #1 clears
    _run(t0 + 63, P2, statef, sent)              # #2 appears (distinct op_key)
    _run(t0 + 124, P2, statef, sent)             # push1 for instance 2
    assert sent == [("red-team", "stuck"), ("red-team", "stuck")]   # BOTH notified

def test_read_instance_n_fallback_is_1(tmp_path):
    # fail-open: absent/corrupt ledger -> instance_n 1 (bounded D-A gap, never raise)
    assert N._read_instance_n({}, "red-team", "abc") == 1
    assert N._read_instance_n({"red-team|abc": {"instance_n": 3}}, "red-team", "abc") == 3
    assert N._read_instance_n({"red-team|abc": {}}, "red-team", "abc") == 1


# --- ITEM 0 (d): APNs for a permission prompt, once per row -------------------------------------------------------
def test_a_stuck_permission_prompt_gets_one_apns_push_at_push1_and_none_after(statef):
    t0 = _epoch(2026, 12, 1, 18, 16)
    present = {"menu:pm-x:abcd:1": {"agent": "pm-x", "question": "Do you want to proceed?"}}
    apns, sent = [], []
    run = lambda now, p: N.permission_backstop(now=now, state_path=statef, scan=lambda: p,  # noqa: E731
                                               send=lambda *a: sent.append(a), apns=lambda k, s: apns.append((k, s)) or True)
    run(t0, present)
    assert apns == []                                            # inside the 60 s
    acts = run(t0 + 61, present)
    assert apns == [("menu:pm-x:abcd:1", "pm-x")] and ("menu:pm-x:abcd:1", "apns") in acts
    run(t0 + 200, present)
    run(_epoch(2026, 12, 2, 8, 1), present)                      # the overnight push2 is Telegram only
    assert len(apns) == 1 and len(sent) == 2
    run(_epoch(2026, 12, 2, 8, 5), {})                           # cleared: nothing is pushed for a clear
    assert len(apns) == 1


def test_an_apns_fault_never_costs_the_telegram_line(statef):
    t0 = _epoch(2026, 12, 1, 18, 16)
    present = {"menu:pm-x:abcd:1": {"agent": "pm-x", "question": "Q"}}
    sent = []

    def boom(k, s):
        raise RuntimeError("gateway down")

    for t in (t0, t0 + 61):
        N.permission_backstop(now=t, state_path=statef, scan=lambda: present, send=lambda *a: sent.append(a), apns=boom)
    assert len(sent) == 1


def test_the_apns_push_names_the_prompt_instance_for_the_gateway_to_check(monkeypatch):
    got = {}
    monkeypatch.setattr(N, "_direct_push", lambda field, rid, body=None: got.update(field=field, rid=rid, body=body) or True)
    assert _REAL_PERM_PUSH("menu:pm-x:abcd1234abcd1234:3", "pm-x") is True
    assert got == {"field": "perm_session", "rid": "menu:pm-x:abcd1234abcd1234:3",
                   "body": {"perm_session": "pm-x", "perm_key": "abcd1234abcd1234:3"}}


def test_a_telegram_failure_or_a_scan_miss_never_pushes_the_same_row_twice(statef):
    """r1 SF2: push1 retries while Telegram fails, and a one-beat miss drops the backstop state; APNs stays once."""
    t0 = _epoch(2026, 12, 1, 18, 16)
    present = {"menu:pm-x:abcd:1": {"agent": "pm-x", "question": "Q"}}
    apns = []

    def tg_down(*a):
        raise RuntimeError("tg-notify timed out")

    beat = lambda t, p, send=tg_down: N.permission_backstop(now=t, state_path=statef, scan=lambda: p,  # noqa: E731
                                                             send=send, apns=lambda k, s: apns.append(k) or True)
    beat(t0, present)
    for i in range(1, 5):
        beat(t0 + 60 * i + 1, present)                           # push1 keeps retrying: Telegram is down
    beat(t0 + 400, {})                                           # one beat the scan misses it
    beat(t0 + 460, present)
    beat(t0 + 530, present, send=lambda *a: None)
    assert apns == ["menu:pm-x:abcd:1"]


def test_a_row_gone_for_three_beats_may_push_again_when_asked_again(statef):
    t0 = _epoch(2026, 12, 1, 18, 16)
    present = {"menu:pm-x:abcd:1": {"agent": "pm-x", "question": "Q"}}
    apns = []
    beat = lambda t, p: N.permission_backstop(now=t, state_path=statef, scan=lambda: p, send=lambda *a: None,  # noqa: E731
                                              apns=lambda k, s: apns.append(k) or True)
    beat(t0, present); beat(t0 + 61, present)
    for i in range(3):
        beat(t0 + 120 + 60 * i, {})
    beat(t0 + 400, present); beat(t0 + 461, present)
    assert apns == ["menu:pm-x:abcd:1", "menu:pm-x:abcd:1"]


def _beats(statef, times, present, apns):
    for t in times:
        N.permission_backstop(now=t, state_path=statef, scan=lambda: present, send=lambda *a: None,
                              apns=lambda k, s: apns.append(k) or True)


def test_quiet_hours_hold_the_permission_push_and_it_goes_once_they_end(statef, monkeypatch):
    """r2 BLOCKER: Settings > Notifications applies to this push like every card push."""
    present = {"menu:pm-x:abcd:1": {"agent": "pm-x", "question": "Q"}}
    apns, mode = [], {"d": N.notify_policy.QUIET}
    monkeypatch.setattr(N.notify_policy, "decision", lambda event, agent, *a, **k: mode["d"])
    _beats(statef, (1000.0, 1061.0, 1200.0), present, apns)
    assert apns == []
    mode["d"] = N.notify_policy.OK
    _beats(statef, (1300.0, 1400.0), present, apns)
    assert apns == ["menu:pm-x:abcd:1"]


def test_a_muted_agent_never_gets_a_permission_push(statef, monkeypatch):
    present = {"menu:pm-x:abcd:1": {"agent": "pm-x", "question": "Q"}}
    apns, mode = [], {"d": N.notify_policy.SUPPRESSED}
    monkeypatch.setattr(N.notify_policy, "decision", lambda event, agent, *a, **k: mode["d"])
    _beats(statef, (1000.0, 1061.0), present, apns)
    mode["d"] = N.notify_policy.OK                              # switching back to All does not flood old prompts
    _beats(statef, (1200.0, 1300.0), present, apns)
    assert apns == []


def test_an_overlapping_beat_that_already_pushed_the_row_is_not_repeated(statef, monkeypatch):
    """r2 SF1: a done notify.apns ledger row from the other beat counts as pushed."""
    present = {"menu:pm-x:abcd:1": {"agent": "pm-x", "question": "Q"}}
    apns = []
    monkeypatch.setattr(N, "_perm_already_pushed", lambda op_key: op_key == "menu:pm-x:abcd:1")
    _beats(statef, (1000.0, 1061.0, 1200.0), present, apns)
    assert apns == []



def test_only_a_recent_done_push_stands_for_this_sighting(monkeypatch):
    """r3 SF-2: an old done row must not block a re-asked prompt forever."""
    from datetime import datetime, timezone, timedelta
    now = datetime(2026, 12, 2, 14, 0, tzinfo=timezone.utc)
    rows = {"r": []}

    class _L:
        def canonical_hash(self, action, args):
            return "h"

        def show(self, action_hash=None):
            return rows["r"]

    monkeypatch.setattr(N, "_ledger", lambda: _L())
    monkeypatch.undo()                                   # the autouse stub replaced it; test the real one
    monkeypatch.setattr(N, "_ledger", lambda: _L())
    rows["r"] = [{"state": "done", "finished_at": (now - timedelta(seconds=60)).isoformat()}]
    assert N._perm_already_pushed("menu:s:d:1", now=now.timestamp()) is True
    rows["r"] = [{"state": "done", "finished_at": (now - timedelta(hours=2)).isoformat()}]
    assert N._perm_already_pushed("menu:s:d:1", now=now.timestamp()) is False
    rows["r"] = [{"state": "uncertain", "finished_at": now.isoformat()}]
    assert N._perm_already_pushed("menu:s:d:1", now=now.timestamp()) is False



def test_an_identical_prompt_asked_again_before_any_gateway_read_is_a_new_row():
    """r4: answered (gone), asked again while nothing polled -> the next instance, as the gateway will number it."""
    led = {"s|d": {"instance_n": 1, "phase": "gone", "answered": True}}
    assert N._read_instance_n(led, "s", "d") == 2
    led["s|d"]["phase"] = "present"
    assert N._read_instance_n(led, "s", "d") == 1
    assert N._read_instance_n({}, "s", "d") == 1
