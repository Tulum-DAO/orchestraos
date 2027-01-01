"""Overdue reminders re-push the SAME card (approval.py repush, register rule 4a).

A carded row past its by-when that is still the owner's move gets its own card back in place, with a new
"still open: <what>" title: at overdue, then at most every three days, never a second card. A crash
between the repush and the register mark never pushes twice. The answer on a re-pushed card is read
as a new answer: a Yes after an earlier "Not now" hands the work over. All data is synthetic."""
import os
import sqlite3

import pytest

from accountability import ledger as acct
from postcall import pipeline
from postcall.effects import Effect

from .test_live_sends import APPROVAL_CLI, _approval_row, _live
from .test_register_live import OFFER
from .test_register_switch import (NOW, World, _offered, _process, _two_items, led, register_mode,  # noqa: F401
                                   world)

DAY = 86400
LATER = NOW + 30 * DAY      # long past the row's by-when


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """The ledger's clock follows the sweep's `now`, so "went out at" is test time."""
    import datetime as dt

    from postcall import ledger as pledger
    t = {"now": NOW}
    monkeypatch.setattr(pledger, "_now", lambda: dt.datetime.fromtimestamp(t["now"], dt.timezone.utc)
                        .isoformat(timespec="seconds"))
    real = pipeline.file_register

    def file_register(led, world, *, now=None):
        t["now"] = now
        return real(led, world, now=now)
    monkeypatch.setattr(pipeline, "file_register", file_register)
    return t


@pytest.fixture(autouse=True)
def uncapped(monkeypatch):
    """These tests pin the cadence itself, far past the by-when and past two re-sends; the cap and the
    stale cut-off have their own tests (test_register_repush_cap.py)."""
    monkeypatch.setattr(pipeline, "REPUSH_MAX", 99)
    monkeypatch.setattr(pipeline, "REPUSH_STALE_AFTER_S", 10 ** 9)


class RepushWorld(World):
    """A repush puts the card back to pending: its earlier answer is cleared."""

    def send(self, effect):
        if effect.kind == "repush":
            self.answers.pop(effect.payload["request"], None)
        return super().send(effect)


class DeferredWorld(RepushWorld):
    """approval.py repush exit 6: the card is updated, the backstop delivers the push later."""

    def __init__(self, register):
        super().__init__(register)
        self.notified = {}

    def send(self, effect):
        ext = super().send(effect)
        return ext + "-deferred" if effect.kind == "repush" else ext

    def card_notified_at(self, rid):
        return self.notified.get(rid)


def _repushes(world, oid=None):
    """Repushes sent (for one row when oid is given: the owed row is overdue too and has its own)."""
    return [e for e in world.sent if e.kind == "repush" and oid in (None, e.payload["obligation"])]


def _promised(world):
    return next(r for r in acct.open_obligations(path=world.register_path) if r["direction"] == "promised")


def test_an_overdue_offered_row_repushes_its_same_card_once(led, world, monkeypatch):
    offer, apr = _offered(led, world, monkeypatch)
    pipeline.file_register(led, world, now=LATER)
    pipeline.file_register(led, world, now=LATER)
    (rp,) = _repushes(world, offer.payload["obligation"])
    assert rp.payload["request"] == apr and rp.payload["seq"] == 1
    assert rp.payload["obligation"] == offer.payload["obligation"]
    assert rp.payload["title"].startswith("still open: ")
    assert [e.kind for e in world.sent].count("offer") == 1          # never a second card
    assert _promised(world)["last_reminded_at"] == LATER


def test_a_repush_payload_carries_the_answered_at_it_read(led, world, monkeypatch):
    """The stamp read before planning rides on the payload. None means the card had never been answered."""
    offer, apr = _offered(led, world, monkeypatch)
    pipeline.file_register(led, world, now=LATER)
    (rp,) = _repushes(world, offer.payload["obligation"])
    assert rp.payload["answered_at"] is None
    stamp = "2026-12-01T18:04:00+00:00"
    world.card_answered_at = lambda rid, _apr=apr, _stamp=stamp: _stamp if rid == _apr else None
    pipeline.file_register(led, world, now=LATER + 3 * DAY + 1)
    second = _repushes(world, offer.payload["obligation"])[-1]
    assert second.payload["seq"] == 2 and second.payload["answered_at"] == stamp


def test_the_next_repush_waits_three_days_and_takes_the_next_seq(led, world, monkeypatch):
    offer, apr = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    pipeline.file_register(led, world, now=LATER)
    pipeline.file_register(led, world, now=LATER + 2 * DAY)
    assert len(_repushes(world, oid)) == 1
    pipeline.file_register(led, world, now=LATER + 3 * DAY + 1)
    assert [(e.payload["request"], e.payload["seq"]) for e in _repushes(world, oid)] == [(apr, 1), (apr, 2)]


def test_a_lost_register_mark_never_pushes_twice(led, world, monkeypatch):
    offer, _ = _offered(led, world, monkeypatch)
    pipeline.file_register(led, world, now=LATER)
    oid = offer.payload["obligation"]
    acct._set(oid, world.register_path, last_reminded_at=None)   # the register mark was lost
    pipeline.file_register(led, world, now=LATER + 60)
    assert len(_repushes(world, oid)) == 1
    assert acct.get(oid, path=world.register_path)["last_reminded_at"] == LATER   # re-made from the plan


def test_quiet_hours_hold_a_repush_and_the_cadence_counts_from_when_it_went_out(led, world, monkeypatch):
    from postcall import ledger as pledger
    offer, _ = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    monkeypatch.setattr(pledger, "_throttle_now", lambda: "2026-12-03T04:00:00+00:00")   # 23:00 local
    world.throttled = True
    pipeline.file_register(led, world, now=LATER)
    pipeline.file_register(led, world, now=LATER + 4 * DAY)  # still held: no second one piles up
    assert _repushes(world, oid) == []
    assert [e["effect_id"] for e in led.effects() if e["kind"] == "repush" and oid in e["effect_id"]] == \
        [f"repush:{oid}:s1"]
    monkeypatch.setattr(pledger, "_throttle_now", lambda: "2026-12-03T15:00:00+00:00")   # 10:00 local
    pipeline.file_register(led, world, now=LATER + 4 * DAY + 600)
    pipeline.file_register(led, world, now=LATER + 4 * DAY + 700)
    assert [e.payload["seq"] for e in _repushes(world, oid)] == [1]
    assert acct.get(oid, path=world.register_path)["last_reminded_at"] == LATER + 4 * DAY + 600


def test_an_answer_while_a_repush_is_held_drops_the_repush(led, tmp_path, monkeypatch):
    from postcall import ledger as pledger
    world = RepushWorld(str(tmp_path / "register" / "obligations.db"))
    offer, apr = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    monkeypatch.setattr(pledger, "_throttle_now", lambda: "2026-12-03T04:00:00+00:00")
    world.throttled = True
    pipeline.file_register(led, world, now=LATER)            # overdue, held by quiet hours
    world.answers[apr] = ("resumed", 1)                      # the owner says Yes on the card meanwhile
    pipeline.apply_register_answers(led, world)
    monkeypatch.setattr(pledger, "_throttle_now", lambda: "2026-12-03T15:00:00+00:00")
    pipeline.file_register(led, world, now=LATER + 600)
    assert _repushes(world, oid) == []                       # sending it would have wiped the Yes
    assert len([e for e in world.sent if e.kind == "dispatch"]) == 1
    assert acct.get(oid, path=world.register_path)["status"] == "handed"


def test_an_answer_on_the_card_before_a_held_repush_goes_out_is_never_wiped(led, tmp_path, monkeypatch):
    from postcall import sweep  # noqa: F401  (the sweep runs recovery before it reads answers)
    from postcall import ledger as pledger
    world = RepushWorld(str(tmp_path / "register" / "obligations.db"))
    offer, apr = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    monkeypatch.setattr(pledger, "_throttle_now", lambda: "2026-12-03T04:00:00+00:00")
    world.throttled = True
    pipeline.file_register(led, world, now=LATER)            # repush planned, held overnight
    world.answers[apr] = ("resumed", 1)                      # answered on the card before morning
    monkeypatch.setattr(pledger, "_throttle_now", lambda: "2026-12-03T15:00:00+00:00")
    led.run_pending(world)                                   # morning recovery runs before answers
    assert _repushes(world, oid) == []
    pipeline.apply_register_answers(led, world)
    assert len([e for e in world.sent if e.kind == "dispatch"]) == 1
    assert acct.get(oid, path=world.register_path)["status"] == "handed"


def test_after_a_dropped_repush_the_next_one_takes_the_next_seq_and_its_answer_is_read(led, tmp_path, monkeypatch):
    from postcall import ledger as pledger
    world = RepushWorld(str(tmp_path / "register" / "obligations.db"))
    offer, apr = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    monkeypatch.setattr(pledger, "_throttle_now", lambda: "2026-12-03T04:00:00+00:00")
    world.throttled = True
    pipeline.file_register(led, world, now=LATER)            # s1 held
    world.answers[apr] = ("resumed", 2)                      # Not now, given overnight: s1 is dropped
    pipeline.apply_register_answers(led, world)
    monkeypatch.setattr(pledger, "_throttle_now", lambda: "2026-12-03T15:00:00+00:00")
    pipeline.file_register(led, world, now=LATER + 600)
    assert _repushes(world, oid) == []
    pipeline.file_register(led, world, now=LATER + 4 * DAY)  # still overdue and declined: s2 goes out
    assert [e.payload["seq"] for e in _repushes(world, oid)] == [2]
    world.answers[apr] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    assert len([e for e in world.sent if e.kind == "dispatch"]) == 1
    assert acct.get(oid, path=world.register_path)["status"] == "handed"


def test_a_deferred_push_holds_the_next_until_it_is_delivered_and_counts_from_then(led, tmp_path, monkeypatch):
    world = DeferredWorld(str(tmp_path / "register" / "obligations.db"))
    offer, apr = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    pipeline.file_register(led, world, now=LATER)            # s1 updated, push deferred
    pipeline.file_register(led, world, now=LATER + 5 * DAY)  # still not delivered: hold
    assert [e.payload["seq"] for e in _repushes(world, oid)] == [1]
    world.notified[apr] = LATER + 4 * DAY                    # the backstop delivered it on day 4
    pipeline.file_register(led, world, now=LATER + 6 * DAY)  # 2 days after delivery: wait
    assert [e.payload["seq"] for e in _repushes(world, oid)] == [1]
    assert acct.get(oid, path=world.register_path)["last_reminded_at"] == LATER + 4 * DAY
    pipeline.file_register(led, world, now=LATER + 7 * DAY + 1)
    assert [e.payload["seq"] for e in _repushes(world, oid)] == [1, 2]


def test_yes_on_a_repushed_card_after_not_now_hands_the_work_over(led, tmp_path, monkeypatch):
    world = RepushWorld(str(tmp_path / "register" / "obligations.db"))
    offer, apr = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    world.answers[apr] = ("resumed", 2)                      # Not now
    pipeline.apply_register_answers(led, world)
    assert acct.get(oid, path=world.register_path)["status"] == "declined"
    pipeline.file_register(led, world, now=LATER)            # overdue: the same card comes back
    assert len(_repushes(world, oid)) == 1
    pipeline.apply_register_answers(led, world)              # pending again: nothing to apply
    assert [e for e in world.sent if e.kind == "dispatch"] == []
    world.answers[apr] = ("resumed", 1)                      # Yes, this time
    pipeline.apply_register_answers(led, world)
    pipeline.apply_register_answers(led, world)
    (d,) = [e for e in world.sent if e.kind == "dispatch"]
    assert d.payload["obligation"] == oid and d.payload["agent_work"] == "draft the pricing deck email"
    assert acct.get(oid, path=world.register_path)["status"] == "handed"
    assert [(e.effect_id, e.payload["request"]) for e in world.sent if e.kind == "rack"] == \
        [(f"rack:{apr}", apr), (f"rack:{apr}:s1", apr)]


def test_not_now_again_on_a_repushed_card_keeps_it_declined(led, tmp_path, monkeypatch):
    world = RepushWorld(str(tmp_path / "register" / "obligations.db"))
    offer, apr = _offered(led, world, monkeypatch)
    world.answers[apr] = ("resumed", 2)
    pipeline.apply_register_answers(led, world)
    pipeline.file_register(led, world, now=LATER)
    world.answers[apr] = ("resumed", 2)
    pipeline.apply_register_answers(led, world)
    assert acct.get(offer.payload["obligation"], path=world.register_path)["status"] == "declined"
    assert [e for e in world.sent if e.kind == "dispatch"] == []
    assert len([e for e in world.sent if e.kind == "rack"]) == 2


def test_an_owed_rows_later_reminders_repush_its_one_reminder_card(led, world, monkeypatch):
    _process(led, world, _two_items(), monkeypatch)
    pipeline.file_register(led, world, now=LATER)
    owed = next(r for r in acct.open_obligations(path=world.register_path) if r["direction"] == "owed")
    rem = next(e for e in world.sent if e.kind == "remind" and e.payload["obligation"] == owed["id"])
    pipeline.file_register(led, world, now=LATER + 3 * DAY + 1)
    owed_rp = [e for e in _repushes(world) if e.payload["obligation"] == owed["id"]]
    assert [(e.payload["request"], e.payload["seq"]) for e in owed_rp] == [(world.find(rem), 1)]
    assert owed_rp[0].payload["title"].startswith("still open: Dana Reyes owes you")
    assert [e.kind for e in world.sent].count("remind") == 1


# --- compare-and-set on the way out: the stamp we read, and a refusal that means "apply the answer" ---

STAMP = "2026-12-01T18:04:00+00:00"


class _Cli:
    def __init__(self, returncode, stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, "", stderr


def _repush_effect(**extra):
    payload = {"request": "apr_synthetic", "seq": 1, "title": "still open: send the pricing deck",
               "obligation": "obl_synthetic", "answered_at": None}
    payload.update(extra)
    return Effect("repush:obl_synthetic:s1", "repush", payload)


def _capture_repush(monkeypatch, result):
    from postcall import effects
    calls = []
    monkeypatch.setattr(effects._subprocess, "run", lambda argv, *a, **kw: calls.append(list(argv)) or result)
    return effects, calls


def test_repush_passes_if_answered_at_none_and_a_stamp(tmp_path, monkeypatch):
    monkeypatch.setenv("POSTCALL_APPROVAL_CLI", _cli_file(tmp_path, with_flag=True))
    effects, calls = _capture_repush(monkeypatch, _Cli(0))
    live = effects.Live()
    assert live.send(_repush_effect()).startswith("repush-apr_synthetic-s1")
    assert live.send(_repush_effect(answered_at=STAMP)).startswith("repush-apr_synthetic-s1")
    flags = [argv[argv.index("--if-answered-at") + 1] for argv in calls]
    assert flags == ["none", STAMP]


def test_an_answered_since_exit_drops_the_repush_and_does_not_retry(tmp_path, monkeypatch):
    from postcall import ledger
    effects, calls = _capture_repush(monkeypatch, _Cli(
        4, "REFUSED: answered-since: apr_synthetic was answered at 2026-12-01T18:05:00+00:00 ('Yes'), "
           "after you read it; apply that answer instead\n"))
    led = ledger.Ledger(str(tmp_path / "ledger.db"))
    led.plan(_repush_effect(), call_id=None)
    led.run_pending(effects.Live())
    row = led.effects()[0]
    assert row["state"] == "dropped" and row["attempts"] == 0
    ledger.Ledger(led.path).run_pending(effects.Live())   # the next sweep
    assert len(calls) == 1


def test_any_other_exit_4_fails_the_repush(tmp_path, monkeypatch):
    from postcall import ledger
    effects, calls = _capture_repush(monkeypatch, _Cli(
        4, "REFUSED: apr_synthetic changed under us: not repushed\n"))
    led = ledger.Ledger(str(tmp_path / "ledger.db"))
    led.plan(_repush_effect(), call_id=None)
    led.run_pending(effects.Live())
    row = led.effects()[0]
    assert row["state"] == "sent" and row["attempts"] == 1 and "repush failed rc=4" in row["last_error"]
    ledger.Ledger(led.path).run_pending(effects.Live())   # the next sweep retries a failure
    assert len(calls) == 2 and ledger.Ledger(led.path).effects()[0]["attempts"] == 2


# --- the live adapter, against the fenced scratch approvals DB with the real CLI ------------------

def _cli_has_repush():
    with open(APPROVAL_CLI) as f:
        return '"repush"' in f.read()


@pytest.mark.skipif(not _cli_has_repush(), reason="approval.py repush lands with PR #783")
def test_a_repush_reopens_the_same_card_with_the_new_title(request, monkeypatch):
    live = _live(request, monkeypatch, APPROVAL_CLI)
    rid = live.send(Effect("offer:obl_000000000009", "offer", {**OFFER, "obligation": "obl_000000000009"}))
    with sqlite3.connect(os.environ["APPROVAL_DB_PATH"]) as c:
        c.execute("UPDATE approval_requests SET status='resumed', option_n=2, answer='Not now', "
                  "resume_acked_at='2026-12-02T15:00:00+00:00' WHERE id=?", (rid,))
    rp = Effect("repush:obl_000000000009:s1", "repush", {"request": rid, "seq": 1, "obligation": "obl_000000000009",
                                                          "title": "still open: Send Dana the pricing deck"})
    assert live.find(rp) is None
    assert live.card_has_new_answer(rid) is False            # that answer was acked
    assert live.send(rp).startswith(f"repush-{rid}-s1")
    row = _approval_row(rid)
    assert row["status"] == "pending" and row["question"] == "still open: Send Dana the pricing deck"
    assert live.request_answer(rid) == ("pending", None)
    assert live.find(rp) == f"repush-{rid}-s1-deferred"     # found later: the cadence waits for notified_at
    assert live.send(rp).startswith(f"repush-{rid}-s1")      # the same seq again is a no-op retry
    assert live.card_seq(rid) == 1
    # The old answer's ack, still pending from before the repush, is history now: it never acks seq 1.
    old_ack = Effect(f"rack:{rid}", "rack", {"request": rid})
    assert live.find(old_ack) == f"rack-{rid}-superseded" and live.send(old_ack) == f"rack-{rid}-superseded"
    assert _approval_row(rid)["resume_acked_at"] is None
    new_ack = Effect(f"rack:{rid}:s1", "rack", {"request": rid, "seq": 1})
    assert live.find(new_ack) is None
    with sqlite3.connect(os.environ["APPROVAL_DB_PATH"]) as c:
        c.execute("UPDATE approval_requests SET status='resumed', option_n=1, answer='Yes' WHERE id=?", (rid,))
    assert live.card_has_new_answer(rid) is True             # a repush now would wipe this Yes



# --- a card that can never be re-pushed (retired, closed elsewhere) is not re-planned ----------------

def _cli_file(tmp_path, with_flag):
    """A stand-in approval CLI path: only its text is read, to see whether it knows --if-answered-at."""
    p = tmp_path / ("approval_flag.py" if with_flag else "approval_old.py")
    p.write_text('rp.add_argument("--if-answered-at")\n' if with_flag else 'rp.add_argument("--seq")\n')
    return str(p)


def test_repush_leaves_out_if_answered_at_when_the_cli_does_not_know_it(tmp_path, monkeypatch):
    monkeypatch.setenv("POSTCALL_APPROVAL_CLI", _cli_file(tmp_path, with_flag=False))
    effects, calls = _capture_repush(monkeypatch, _Cli(0))
    assert effects.Live().send(_repush_effect(answered_at=STAMP)).startswith("repush-apr_synthetic-s1")
    assert "--if-answered-at" not in calls[0]


def test_a_retired_card_refusal_marks_the_repush_gone_and_does_not_retry(tmp_path, monkeypatch):
    from postcall import ledger
    effects, calls = _capture_repush(monkeypatch, _Cli(
        4, "REFUSED: apr_synthetic is retired; only a pending or resumed card can be repushed\n"))
    led = ledger.Ledger(str(tmp_path / "ledger.db"))
    led.plan(_repush_effect(), call_id=None)
    led.run_pending(effects.Live())
    row = led.effects()[0]
    assert row["state"] == "gone" and row["attempts"] == 0
    ledger.Ledger(led.path).run_pending(effects.Live())   # the next sweep
    assert len(calls) == 1


def test_an_answer_still_being_handed_over_is_a_retry_not_gone(tmp_path, monkeypatch):
    from postcall import ledger
    effects, calls = _capture_repush(monkeypatch, _Cli(
        4, "REFUSED: apr_synthetic is answered: its answer is still being handed to the author; repush after "
           "it is resumed; only a pending or resumed card can be repushed\n"))
    led = ledger.Ledger(str(tmp_path / "ledger.db"))
    led.plan(_repush_effect(), call_id=None)
    led.run_pending(effects.Live())
    row = led.effects()[0]
    assert row["state"] == "sent" and row["attempts"] == 1


class GoneWorld(RepushWorld):
    """approval.py refuses every repush: the card was retired."""

    def send(self, effect):
        if effect.kind == "repush":
            from postcall.effects import CardGone
            raise CardGone("REFUSED: retired")
        return super().send(effect)


class BrokenWorld(RepushWorld):
    """Every repush fails (the CLI is broken)."""

    def send(self, effect):
        if effect.kind == "repush":
            raise RuntimeError("approval.py repush failed rc=1")
        return super().send(effect)


def _repush_slots(led, oid):
    """This row's repush slots (the owed row in the fixture is overdue too and has its own)."""
    return [e for e in led.effects() if e["kind"] == "repush" and f"repush:{oid}:" in e["effect_id"]]


def test_a_gone_cards_row_gets_no_more_repush_slots(led, world, monkeypatch):
    world.__class__ = GoneWorld
    oid = _offered(led, world, monkeypatch)[0].payload["obligation"]
    pipeline.file_register(led, world, now=LATER)
    assert [e["state"] for e in _repush_slots(led, oid)] == ["gone"]
    from postcall.ledger import Ledger
    for k in range(1, 4):                       # sweeps every few minutes, then days later
        pipeline.file_register(Ledger(led.path), world, now=LATER + k * 300)
    pipeline.file_register(Ledger(led.path), world, now=LATER + 10 * DAY)
    assert len(_repush_slots(led, oid)) == 1


def test_a_failed_repush_waits_the_reminder_interval_before_a_new_slot(led, world, monkeypatch):
    from postcall.ledger import MAX_EFFECT_ATTEMPTS
    world.__class__ = BrokenWorld
    oid = _offered(led, world, monkeypatch)[0].payload["obligation"]
    from postcall.ledger import Ledger
    for k in range(MAX_EFFECT_ATTEMPTS + 3):     # one sweep (one Ledger) every five minutes
        pipeline.file_register(Ledger(led.path), world, now=LATER + k * 300)
    slots = _repush_slots(led, oid)
    assert len(slots) == 1 and slots[0]["state"] == "failed"
    pipeline.file_register(Ledger(led.path), world, now=LATER + 3 * DAY + 1)
    assert len(_repush_slots(led, oid)) == 2


class AnsweredWorld(RepushWorld):
    """The card shows an answer the sweep does not apply (a write-in waits for a hand), so every repush
    slot is set aside (obsolete) before it is sent."""

    def card_has_new_answer(self, rid):
        return True


def test_a_set_aside_repush_waits_the_reminder_interval_before_a_new_slot(led, world, monkeypatch):
    from postcall.ledger import Ledger
    world.__class__ = AnsweredWorld
    oid = _offered(led, world, monkeypatch)[0].payload["obligation"]
    for k in range(6):                          # one sweep every five minutes
        pipeline.file_register(Ledger(led.path), world, now=LATER + k * 300)
    slots = _repush_slots(led, oid)
    assert [e["state"] for e in slots] == ["obsolete"]
    pipeline.file_register(Ledger(led.path), world, now=LATER + 3 * DAY + 1)
    assert len(_repush_slots(led, oid)) == 2


def test_a_gone_repush_is_reported_by_the_ledger(tmp_path, monkeypatch):
    from postcall import ledger
    effects, _ = _capture_repush(monkeypatch, _Cli(
        4, "REFUSED: apr_synthetic is retired; only a pending or resumed card can be repushed\n"))
    led = ledger.Ledger(str(tmp_path / "ledger.db"))
    led.plan(_repush_effect(), call_id=None)
    led.run_pending(effects.Live())
    assert [g["effect_id"] for g in led.gone_effects()] == ["repush:obl_synthetic:s1"]
    assert led.failed_effects() == []


def test_an_owed_row_freed_from_its_retired_reminder_card_stays_free(led, world, monkeypatch):
    """A retire turned the owed row into a tracking line (open, no card, no due): the post-run re-mark never puts it
    back on the retired reminder card, and no new reminder goes out."""
    _process(led, world, _two_items(), monkeypatch)
    pipeline.file_register(led, world, now=LATER)
    owed = next(r for r in acct.open_obligations(path=world.register_path) if r["direction"] == "owed")
    rem = next(e for e in world.sent if e.kind == "remind" and e.payload["obligation"] == owed["id"])
    world.answers[world.find(rem)] = ("retired", None)
    acct._set(owed["id"], world.register_path, status="open", card_id=None, by_when=None)
    for n in range(1, 4):
        pipeline.file_register(led, world, now=LATER + n * DAY)
    row = acct.get(owed["id"], path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None)
    assert [e.kind for e in world.sent].count("remind") == 1
