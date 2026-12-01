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


class RepushWorld(World):
    """A repush puts the card back to pending: its earlier answer is cleared."""

    def send(self, effect):
        if effect.kind == "repush":
            self.answers.pop(effect.payload["request"], None)
        return super().send(effect)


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


def test_quiet_hours_hold_a_repush(led, world, monkeypatch):
    from postcall import ledger as pledger
    offer, _ = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    monkeypatch.setattr(pledger, "_throttle_now", lambda: "2026-12-03T04:00:00+00:00")   # 23:00 local
    world.throttled = True
    pipeline.file_register(led, world, now=LATER)
    assert _repushes(world, oid) == []                       # held, still planned
    monkeypatch.setattr(pledger, "_throttle_now", lambda: "2026-12-03T15:00:00+00:00")   # 10:00 local
    pipeline.file_register(led, world, now=LATER + 600)
    assert [e.payload["seq"] for e in _repushes(world, oid)] == [1]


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
    assert live.send(rp) == f"repush-{rid}-s1"
    row = _approval_row(rid)
    assert row["status"] == "pending" and row["question"] == "still open: Send Dana the pricing deck"
    assert live.request_answer(rid) == ("pending", None)
    assert live.find(rp) == f"repush-{rid}-s1"
    assert live.send(rp) == f"repush-{rid}-s1"               # the same seq again is a no-op retry

