"""A multi-select (batch) answer reaches the agent once, and reads as labels.

The live lab of 2026-11-28 (card "MENU-LAB 2: which test colours?"): the gateway's
durable-first submit persisted the batch (status 'answered'), replayed it into the
pane (~5 s: toggle each pick, Submit, verify the menu is gone) and only then acked
the row. A watchdog beat that landed inside those seconds saw an answered, unacked
row and injected a SECOND copy as a digest that read "-> batch — note: [{"part": 0,
"ns": ["1", "2"]}]". These tests pin both halves: the watchdog leaves a fresh batch
row to the live replay for one beat, and any digest of a batch names the picks.
All seams are stubbed; nothing touches a live pane, store or log."""
import os, sys, types
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from approval_schema import ApprovalStore
import approval_resume


def _opts(*labels):
    return [{"n": str(i), "label": l, "input_kind": "direct"}
            for i, l in enumerate(labels, 1)]


_ONE_PART = {
    "question": "MENU-LAB 2: which test colours? (pick any)",
    "options": _opts("Red", "Green", "Blue", "Yellow"),
    "source_session": "lab-seat",
    "checkbox": True, "has_submit": True, "part_count": 1,
    "parts": [{"index": 0, "tab_label": "Colours", "select": "multi",
               "question": "MENU-LAB 2: which test colours? (pick any)",
               "options": _opts("Red", "Green", "Blue", "Yellow")}],
}

_TWO_PARTS = {
    "question": "Lunch order",
    "options": _opts("Soup", "Salad"),
    "source_session": "lab-seat",
    "part_count": 2,
    "parts": [{"index": 0, "tab_label": "Starter", "question": "Starter?",
               "options": _opts("Soup", "Salad")},
              {"index": 1, "tab_label": "Drinks", "question": "Drinks?", "select": "multi",
               "options": _opts("Water", "Juice", "Tea")}],
}


@pytest.fixture
def store(tmp_path):
    s = ApprovalStore(db_path=str(tmp_path / "t.db"))
    s.migrate()
    return s


@pytest.fixture
def seams(monkeypatch):
    """Record every durable send + inject; resolve the creator to a live head."""
    rec = types.SimpleNamespace(sent=[], injected=[])
    monkeypatch.setattr(approval_resume, "_msg_store",
                        lambda: types.SimpleNamespace(send=lambda **kw: rec.sent.append(kw)))
    monkeypatch.setattr(approval_resume, "_default_resolve",
                        lambda aid: ("lab-seat", "direct-live"))
    monkeypatch.setattr(approval_resume, "_default_inject",
                        lambda s, t: rec.injected.append((s, t)) or (True, {}))
    monkeypatch.setattr(approval_resume, "_menu_open_on", lambda s: "")   # never the host's real panes
    return rec


def _batch_row(store, menu, answers):
    rid = store.create(from_agent="lab-seat", question=menu["question"],
                       worker_kind="pane", kind="menu", menu=menu,
                       options=[o["label"] for o in menu["options"]])
    assert store.record_batch_answer(rid, answers, surface="dashboard", answered_by="operator")
    return rid


def _age_answer(store, rid, seconds):
    old = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    c = store._conn()
    try:
        c.execute("UPDATE approval_requests SET answered_at=? WHERE id=?", [old, rid])
        c.commit()
    finally:
        c.close()


def _no_live_pane():
    return set()


# ---------------- the race: the live replay owns the first beat ----------------
def test_watchdog_leaves_a_fresh_batch_answer_to_the_live_replay(store, seams):
    rid = _batch_row(store, _ONE_PART, [{"part": 0, "ns": ["1", "2"]}])
    approval_resume.watchdog(store, live_fn=_no_live_pane)
    assert seams.injected == []                       # no second copy while the replay runs
    assert seams.sent == []
    row = store.get(rid)
    assert row["status"] == "answered"                # the gateway's self-ack still lands
    assert row["resume_attempts"] == 0 and row["last_attempt_at"] is None
    assert store.ack(rid) is True


def test_watchdog_still_delivers_a_batch_the_replay_never_acked(store, seams):
    """Backstop: a gateway that died mid-replay leaves the row 'answered'; one
    beat later the watchdog delivers it, once, with the picks named."""
    rid = _batch_row(store, _ONE_PART, [{"part": 0, "ns": ["1", "2"]}])
    _age_answer(store, rid, approval_resume.WATCHDOG_RETRY_BEAT_SECONDS + 5)
    approval_resume.watchdog(store, live_fn=_no_live_pane)
    assert len(seams.injected) == 1
    assert "-> Red, Green." in seams.injected[0][1]
    assert store.get(rid)["status"] == "resumed"


def test_watchdog_does_not_hold_back_a_single_choice_answer(store, seams):
    """Only batch rows wait for the replay; a one-pick authored menu answer is
    delivered on the first beat exactly as before."""
    menu = dict(_ONE_PART); menu.pop("source_session")
    rid = store.create(from_agent="lab-seat", question=menu["question"], worker_kind="pane",
                       kind="menu", menu=menu, options=["Red", "Green"])
    store.record_answer(rid, "option", None, option_n="1")
    approval_resume.watchdog(store, live_fn=_no_live_pane)
    assert len(seams.injected) == 1 and "-> Red." in seams.injected[0][1]
    assert store.get(rid)["status"] == "resumed"


# ---------------- the digest names the picks, never the wire format ----------------
def test_single_part_batch_digest_reads_the_labels(store):
    rid = _batch_row(store, _ONE_PART, [{"part": 0, "ns": ["1", "2"]}])
    body = approval_resume._menu_digest_body(store.get(rid))
    assert body.startswith(f"[DECISION ANSWERED {rid}] 'MENU-LAB 2: which test colours? (pick any)' -> Red, Green.")
    head = body.split(". Act on it", 1)[0]
    assert "batch" not in head and '"ns"' not in head and "note:" not in head


def test_single_part_batch_digest_keeps_own_words(store):
    rid = _batch_row(store, _ONE_PART, [{"part": 0, "ns": ["3"], "text": "and teal"}])
    body = approval_resume._menu_digest_body(store.get(rid))
    assert "-> Blue, “and teal”." in body


def test_multi_part_batch_digest_names_each_part(store):
    rid = _batch_row(store, _TWO_PARTS, [{"part": 0, "ns": ["2"]}, {"part": 1, "ns": ["1", "3"]}])
    body = approval_resume._menu_digest_body(store.get(rid))
    assert body.startswith(f"[MULTI-PART DECISION ANSWERED {rid}] 'Lunch order' -> ")
    assert "[Starter: Salad] [Drinks: Water, Tea]" in body
    assert '"ns"' not in body


def test_unreadable_batch_falls_back_to_the_old_digest(store):
    """A batch whose answer_text is not a list (hand-edited row) still yields a
    digest rather than a crash; the watchdog must never die on one row."""
    rid = _batch_row(store, _ONE_PART, [{"part": 0, "ns": ["1"]}])
    row = dict(store.get(rid), answer_text="not json")
    body = approval_resume._menu_digest_body(row)
    assert body.startswith(f"[DECISION ANSWERED {rid}]") and "not json" in body
