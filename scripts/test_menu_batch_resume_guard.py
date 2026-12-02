"""The fallback for an undelivered batch answer never types into an open menu and never writes a second inbox row
(gm msg_d0e51e99 (2); avatar-escape-dev msg_fa5a23bd).

12-01: a half-landed batch (apr_ae3f75a5) left its menu open. The fallback wrote the answer to the seat's inbox,
its inject was refused (the menu was up), and nothing was stamped; the watchdog's next beat read the row as a
first try and wrote a SECOND inbox row, then injected once the menu was cleared: one answer, three deliveries.

Real ApprovalStore on a scratch file; the inbox, the pane and the inject are stubs.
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


@pytest.fixture
def box(tmp_path):
    s = ApprovalStore(db_path=str(tmp_path / "t.db"))
    s.migrate()
    row = s.create(from_agent=SESSION, question="LAB which fruits?", worker_kind="pane", kind="menu",
                   menu=MENU, op_key=f"menu:{SESSION}:fruits", options=["Apple", "Banana", "Cherry"])
    rid = row["id"] if isinstance(row, dict) else row
    s.record_batch_answer(rid, ANSWER, surface="web")
    inbox, injected = [], []
    return s, rid, inbox, injected


def _fire(box, *, menu_open, inject_ok=True, reason="busy"):
    s, rid, inbox, injected = box
    return R.fire_menu_batch_resume(
        s.get(rid), ANSWER, store=s, msg_send=lambda row, body: inbox.append(body),
        resolve=lambda agent: (SESSION, None),
        inject=lambda session, body: (injected.append(body) or (True, {})) if inject_ok else (False, {"reason": reason}),
        menu_open_fn=lambda session: menu_open)


def test_an_open_menu_on_the_seat_is_never_typed_into(box):
    s, rid, inbox, injected = box
    out = _fire(box, menu_open=True)
    assert injected == [] and out["reason"] == "menu_open" and not out["injected"]
    row = s.get(rid)
    assert row["status"] == "answered" and row["last_attempt_at"]     # kept, and stamped for the next beat
    assert not row.get("resume_attempts")                              # nothing entered the pane: cheap


def test_a_refused_inject_is_stamped_so_the_watchdog_does_not_write_a_second_inbox_row(box):
    s, rid, inbox, injected = box
    _fire(box, menu_open=False, inject_ok=False, reason="busy")
    assert s.get(rid)["last_attempt_at"], "an unstamped row reads as a first try next beat"
    R.coalesce_menu_injects([s.get(rid)], s, resolve=lambda agent: (SESSION, None),
                            inject=lambda session, body: (True, {}),
                            msg_send=lambda row, body: inbox.append(body))
    assert len(inbox) == 1, inbox                                      # 12-01 wrote two


def test_once_the_menu_is_gone_the_answer_is_delivered_once(box):
    s, rid, inbox, injected = box
    _fire(box, menu_open=True)
    _fire(box, menu_open=False)
    assert len(inbox) == 1 and len(injected) == 1
    assert s.get(rid)["status"] == "resumed"


def test_the_pane_check_defaults_to_the_gateways_menu_read(monkeypatch):
    """No seam passed: the real check reads the seat's pending menu the way the replay does."""
    import watch_gateway as G
    monkeypatch.setattr(G, "_current_menu", lambda session: {"question": "x"} if session == "busy-seat" else None)
    assert R._menu_open_on("busy-seat") is True and R._menu_open_on("idle-seat") is False
    monkeypatch.setattr(G, "_current_menu", lambda session: (_ for _ in ()).throw(RuntimeError("tmux down")))
    assert R._menu_open_on("any") is True                              # unknown = treat as open: wait a beat
