"""One batch answer is delivered once, and never typed into an open menu (gm msg_d0e51e99 (2), msg_d6921b9f;
avatar-escape-dev msg_fa5a23bd).

12-01: a half-landed batch (apr_ae3f75a5) left its menu open. Three writers each delivered the same answer:
  1. fire_menu_batch_resume wrote an inbox row BEFORE looking at the pane (the router delivered it once the menu
     was cleared), then its inject was refused and nothing was stamped;
  2. the watchdog's next beat read the unstamped row as a first try and wrote a SECOND inbox row;
  3. the watchdog's inject landed live after gm's Esc.
Now: while a menu is on the seat's screen nothing is written or typed by either writer, every refused try is
stamped, and once the menu is gone the watchdog delivers the answer exactly once.

Real ApprovalStore on a scratch file; the inbox, the pane read and the inject are stubs.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import approval_resume as R
from approval_schema import ApprovalStore

SESSION = "lab-seat"
MENU = {"question": "LAB which fruits?", "part_count": 1, "walk_complete": True,
        "parts": [{"index": 0, "question": "LAB which fruits?", "tab_label": "Fruits", "select": "multi",
                   "options": [{"n": "1", "label": "Apple"}, {"n": "2", "label": "Banana"},
                               {"n": "3", "label": "Cherry"}, {"n": "4", "label": "Type something"}]}]}
ANSWER = [{"part": 0, "ns": ["1", "2"], "text": "and a mango"}]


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
    row = s.create(from_agent=SESSION, question="LAB which fruits?", worker_kind="pane", kind="menu",
                   menu=MENU, op_key=f"menu:{SESSION}:fruits", options=["Apple", "Banana", "Cherry"])
    s.rid = row["id"] if isinstance(row, dict) else row
    s.record_batch_answer(s.rid, ANSWER, surface="web")
    return s


def test_writer_1_the_fallback_writes_and_types_nothing_while_the_menu_is_open(store):
    seat = Seat(menu_open=True)
    out = R.fire_menu_batch_resume(store.get(store.rid), ANSWER, store=store, **seat.seams())
    assert seat.inbox == [] and seat.typed == [] and out["reason"] == "menu_open"
    row = store.get(store.rid)
    assert row["status"] == "answered" and row["last_attempt_at"]     # kept, stamped for the next beat
    assert not row.get("resume_attempts")                              # nothing entered the pane: cheap


def test_writer_1_a_refused_inject_is_stamped(store):
    """Menu read says clear, the inject is still refused (a menu raced in): stamped, so the next beat is no first try."""
    seat = Seat(menu_open=False)
    seams = {**seat.seams(), "inject": lambda session, body: (False, {"reason": "busy"})}
    R.fire_menu_batch_resume(store.get(store.rid), ANSWER, store=store, **seams)
    assert len(seat.inbox) == 1 and store.get(store.rid)["last_attempt_at"]


def test_writer_2_after_a_refused_inject_the_watchdog_writes_no_second_inbox_row(store):
    seat = Seat(menu_open=False)
    seams = {**seat.seams(), "inject": lambda session, body: (False, {"reason": "busy"})}
    R.fire_menu_batch_resume(store.get(store.rid), ANSWER, store=store, **seams)
    s2 = seat.seams()
    R.coalesce_menu_injects([store.get(store.rid)], store, resolve=s2["resolve"], inject=s2["inject"],
                            msg_send=s2["msg_send"], menu_open_fn=s2["menu_open_fn"])
    assert len(seat.inbox) == 1, seat.inbox                            # 12-01 wrote two
    assert len(seat.typed) == 1          # this race (menu read clear, inject refused) is inbox + inject: two, not three


def test_writer_2_the_watchdog_writes_and_types_nothing_while_the_menu_is_open(store):
    seat = Seat(menu_open=True)
    s = seat.seams()
    out = R.coalesce_menu_injects([store.get(store.rid)], store, resolve=s["resolve"], inject=s["inject"],
                                  msg_send=s["msg_send"], menu_open_fn=s["menu_open_fn"])
    assert seat.inbox == [] and seat.typed == [] and out[0]["reason"] == "menu_open"
    assert store.get(store.rid)["last_attempt_at"]


def test_writer_3_after_the_esc_the_answer_is_delivered_once(store):
    seat = Seat(menu_open=True)
    s = seat.seams()
    R.fire_menu_batch_resume(store.get(store.rid), ANSWER, store=store, **s)
    R.coalesce_menu_injects([store.get(store.rid)], store, resolve=s["resolve"], inject=s["inject"],
                            msg_send=s["msg_send"], menu_open_fn=s["menu_open_fn"])
    seat.menu_open = False                                             # gm's Esc
    R.coalesce_menu_injects([store.get(store.rid)], store, resolve=s["resolve"], inject=s["inject"],
                            msg_send=s["msg_send"], menu_open_fn=s["menu_open_fn"])
    assert seat.deliveries() == 1 and len(seat.typed) == 1, (seat.inbox, seat.typed)
    assert store.get(store.rid)["status"] == "resumed"


def test_the_12_01_sequence_through_the_real_watchdog_delivers_once(store, monkeypatch):
    """The fallback, then watchdog beats while the menu is up, then the Esc, then more beats: one delivery."""
    seat = Seat(menu_open=True)
    monkeypatch.setattr(R, "WATCHDOG_RETRY_BEAT_SECONDS", 0)
    monkeypatch.setattr(R, "_default_resolve", lambda agent: (SESSION, None))
    monkeypatch.setattr(R, "_default_inject", seat.inject)
    monkeypatch.setattr(R, "_default_msg_send", lambda row, body: seat.inbox.append(body))
    monkeypatch.setattr(R, "_menu_open_on", lambda session: "open" if seat.menu_open else "")
    R.fire_menu_batch_resume(store.get(store.rid), ANSWER, store=store)
    for _ in range(3):
        R.watchdog(store, live_fn=lambda: set())
    seat.menu_open = False
    for _ in range(3):
        R.watchdog(store, live_fn=lambda: set())
    assert seat.deliveries() == 1 and len(seat.typed) == 1, (seat.inbox, seat.typed)
    assert store.get(store.rid)["status"] == "resumed"


def test_with_no_live_head_the_durable_record_is_still_written(store):
    seat = Seat(menu_open=False)
    s = {**seat.seams(), "resolve": lambda agent: (None, "no-live-head")}
    out = R.fire_menu_batch_resume(store.get(store.rid), ANSWER, store=store, **s)
    assert len(seat.inbox) == 1 and out["reason"] == "no-live-head"
    assert store.get(store.rid)["last_attempt_at"]


def test_the_pane_check_defaults_to_the_gateways_menu_read(monkeypatch):
    """No seam passed: the real check reads the seat's pending menu the way the replay does; a failed read is read_failed (held, reported apart)."""
    import watch_gateway as G
    monkeypatch.setattr(G, "_current_menu", lambda session: {"question": "x"} if session == "busy-seat" else None)
    assert R._menu_open_on("busy-seat") == "open" and R._menu_open_on("idle-seat") == ""
    monkeypatch.setattr(G, "_current_menu", lambda session: (_ for _ in ()).throw(RuntimeError("tmux down")))
    assert R._menu_open_on("any") == "read_failed"


def test_a_failed_pane_read_holds_the_row_but_says_so(store):
    """r1 SF2: a read that raised is not reported as a menu."""
    seat = Seat(menu_open=False)
    s = {**seat.seams(), "menu_open_fn": lambda session: "read_failed"}
    out = R.fire_menu_batch_resume(store.get(store.rid), ANSWER, store=store, **s)
    assert out["reason"] == "menu_read_failed" and seat.deliveries() == 0
    out = R.coalesce_menu_injects([store.get(store.rid)], store, resolve=s["resolve"], inject=s["inject"],
                                  msg_send=s["msg_send"], menu_open_fn=s["menu_open_fn"])
    assert out[0]["reason"] == "menu_read_failed" and seat.deliveries() == 0


def test_the_watchdog_reads_each_seat_once_per_beat(store):
    """r1 LOW 4: one pane read per seat, however many rows it has."""
    reads = []
    seat = Seat(menu_open=True)
    s = seat.seams()
    rows = [store.get(store.rid)] * 3
    R.coalesce_menu_injects(rows, store, resolve=s["resolve"], inject=s["inject"], msg_send=s["msg_send"],
                            menu_open_fn=lambda session: reads.append(session) or "open")
    assert reads == [SESSION]
