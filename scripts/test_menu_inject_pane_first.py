"""A single-choice answer to an authored menu decision is never written or typed while a menu is on the seat's
screen (gm msg_933f3226: the same pane-first order PR #795 gave the batch fallback).

_fire_menu_inject wrote its inbox row BEFORE resolving the seat, then injected: with a menu up the inject was
refused, and the inbox row was delivered by the router once the menu closed, beside the watchdog's own delivery.
Now the pane is read first: while a menu is up (or the read fails) nothing is written or typed, the row stays
'answered', and the watchdog (pane-first since #795) delivers it once, after the menu is gone.

Real ApprovalStore on a scratch file; the inbox, the pane read and the inject are stubs.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import approval_resume as R
from approval_schema import ApprovalStore

SESSION = "lab-seat"
MENU = {"question": "LAB which fruit?", "options": [{"n": "1", "label": "Apple"}, {"n": "2", "label": "Banana"}]}


class Seat:
    """The seat's pane and inbox: whether a menu is up, what was typed in, what was written to the inbox."""

    def __init__(self, menu_open=True):
        self.menu_open = menu_open
        self.inbox, self.typed = [], []

    def inject(self, session, body):
        if self.menu_open:
            return False, {"reason": "busy"}       # verified_inject refuses a pane with a menu up
        self.typed.append(body)
        return True, {}

    def seams(self):
        return dict(msg_send=lambda row, body: self.inbox.append(body), resolve=lambda agent: (SESSION, None),
                    inject=self.inject, menu_open_fn=lambda session: "open" if self.menu_open else "")

    def deliveries(self):
        return len(self.inbox) + len(self.typed)


@pytest.fixture
def store(tmp_path):
    s = ApprovalStore(db_path=str(tmp_path / "t.db"))
    s.migrate()
    row = s.create(from_agent=SESSION, question="LAB which fruit?", worker_kind="pane", kind="menu",
                   menu=MENU, op_key=f"menu:{SESSION}:fruit", options=["Apple", "Banana"])
    s.rid = row["id"] if isinstance(row, dict) else row
    s.record_answer(s.rid, "option", "Banana", option_n="2", surface="web")
    return s


def test_nothing_is_written_or_typed_while_a_menu_is_open(store):
    seat = Seat(menu_open=True)
    out = R._fire_menu_inject(store.get(store.rid), store, **seat.seams())
    assert seat.inbox == [] and seat.typed == [] and out["reason"] == "menu_open"
    assert store.get(store.rid)["status"] == "answered"                  # kept for the watchdog


def test_a_held_first_delivery_is_a_cheap_try_the_watchdog_retries_next_beat(store):
    """_fire_menu_resume stamps a real attempt before it tries; a held row takes it back (nothing entered the pane)."""
    seat = Seat(menu_open=True)
    store.mark_resumed_fired(store.rid)                                  # the caller's stamp
    R._fire_menu_inject(store.get(store.rid) | {"resumed_at": None}, store, **seat.seams())
    row = store.get(store.rid)
    assert not row.get("resume_attempts") and not row.get("resumed_at") and row["last_attempt_at"]


def test_a_failed_pane_read_holds_the_row_but_says_so(store):
    seat = Seat(menu_open=False)
    s = {**seat.seams(), "menu_open_fn": lambda session: "read_failed"}
    out = R._fire_menu_inject(store.get(store.rid), store, **s)
    assert seat.deliveries() == 0 and out["reason"] == "menu_read_failed"


def test_a_clear_pane_gets_the_durable_record_and_the_inject(store):
    seat = Seat(menu_open=False)
    out = R._fire_menu_inject(store.get(store.rid), store, **seat.seams())
    assert len(seat.inbox) == 1 and len(seat.typed) == 1 and out["reason"] == "delivered"
    assert store.get(store.rid)["status"] == "resumed"


def test_with_no_live_head_the_durable_record_is_still_written(store):
    seat = Seat(menu_open=True)
    s = {**seat.seams(), "resolve": lambda agent: (None, "no-live-head")}
    out = R._fire_menu_inject(store.get(store.rid), store, **s)
    assert len(seat.inbox) == 1 and seat.typed == [] and out["reason"] == "no-live-head"


def test_through_the_real_resume_and_watchdog_the_answer_is_delivered_once(store, monkeypatch):
    """The first delivery while a menu is up, watchdog beats while it stays up, then the menu closes: one delivery."""
    seat = Seat(menu_open=True)
    monkeypatch.setattr(R, "WATCHDOG_RETRY_BEAT_SECONDS", 0)
    monkeypatch.setattr(R, "_default_resolve", lambda agent: (SESSION, None))
    monkeypatch.setattr(R, "_default_inject", seat.inject)
    monkeypatch.setattr(R, "_default_msg_send", lambda row, body: seat.inbox.append(body))
    monkeypatch.setattr(R, "_menu_open_on", lambda session: "open" if seat.menu_open else "")
    R._fire_menu_resume(store.get(store.rid), store, live_fn=lambda: set())   # no live source pane: path (B)
    for _ in range(3):
        R.watchdog(store, live_fn=lambda: set())
    assert seat.deliveries() == 0, (seat.inbox, seat.typed)
    seat.menu_open = False
    for _ in range(3):
        R.watchdog(store, live_fn=lambda: set())
    assert seat.deliveries() == 1 and len(seat.typed) == 1, (seat.inbox, seat.typed)
    assert store.get(store.rid)["status"] == "resumed"


def test_the_take_back_restores_an_earlier_attempts_stamp_not_an_empty_one(store):
    """r1 LOW 1: a watchdog re-fire after a real attempt: the held take-back returns the count and resumed_at to
    the earlier attempt's, so its ack window stands (a take-back that always cleared it would let the next inject
    land inside it)."""
    store.mark_resumed_fired(store.rid)                                  # an earlier real attempt
    before = store.get(store.rid)
    assert before["resume_attempts"] == 1 and before["resumed_at"]
    store.mark_resumed_fired(store.rid)                                  # the caller's stamp for this try
    R._fire_menu_inject(before, store, **Seat(menu_open=True).seams())   # the row as read before that stamp
    after = store.get(store.rid)
    assert after["resume_attempts"] == 1 and after["resumed_at"] == before["resumed_at"]
