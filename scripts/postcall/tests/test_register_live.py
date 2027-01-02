"""Live sends for register cards (DESIGN_postcall-register-switch.md), proven against the fenced
scratch approvals DB with the real CLI: an offer is one menu card keyed by its effect id, its answer
is read back read-only, and the ack is one CLI call."""
import os
import sqlite3

from postcall.effects import Effect

from .test_live_sends import APPROVAL_CLI, _approval_row, _live

OFFER = {"question": "Dana Reyes: want gm to draft the pricing deck email within 2 hours?",
         "summary": "Decide by: Wed Dec 2, 9:00 AM · If no answer: it stays on your list and no agent starts"
                    " · Cost of waiting: you do it yourself\n\nYou promised: Send Dana the pricing deck",
         "options": ["Yes", "Not now"], "obligation": "obl_000000000001"}


def test_an_offer_is_one_menu_card_keyed_by_its_effect_id(request, monkeypatch):
    live = _live(request, monkeypatch, APPROVAL_CLI)
    eff = Effect("offer:obl_000000000001", "offer", OFFER)
    assert live.find(eff) is None
    rid = live.send(eff)
    assert live.find(eff) == rid
    row = _approval_row(rid)
    assert (row["from_agent"], row["op_key"], row["feature"]) == ("postcall-dev", "offer:obl_000000000001", "post_call")
    assert row["question"] == OFFER["question"]
    assert row["summary"].startswith("Decide by: ")
    assert '"Yes"' in row["options"] and '"Not now"' in row["options"]
    assert live.request_answer(rid) == ("pending", None)
    with sqlite3.connect(os.environ["APPROVAL_DB_PATH"]) as c:
        c.execute("UPDATE approval_requests SET status='resumed', option_n=2 WHERE id=?", (rid,))
    assert live.request_answer(rid) == ("resumed", 2)


def test_the_ack_is_seen_once_the_card_is_acked(request, monkeypatch):
    live = _live(request, monkeypatch, APPROVAL_CLI)
    rid = live.send(Effect("offer:obl_000000000002", "offer", {**OFFER, "obligation": "obl_000000000002"}))
    ack = Effect(f"rack:{rid}", "rack", {"request": rid})
    assert live.find(ack) is None
    with sqlite3.connect(os.environ["APPROVAL_DB_PATH"]) as c:
        c.execute("UPDATE approval_requests SET status='resumed', option_n=1, "
                  "resume_acked_at='2026-12-02T15:00:00+00:00' WHERE id=?", (rid,))
    assert live.find(ack) == f"rack-{rid}"


def test_a_handed_offer_dispatch_tells_the_seat_the_return_contract(request, monkeypatch):
    from .test_live_sends import ITEM, MSG_CLI, _scratch_bus
    _scratch_bus(os.environ["MSG_DB_PATH"])
    live = _live(request, monkeypatch, MSG_CLI)
    mid = live.send(Effect("dispatch:cmt_dddddddddddd", "dispatch", {
        "cmt": "cmt_dddddddddddd", "key": "src_4", "seat": "gm", "agent_work": "draft the pricing deck email",
        "decision_src": "apr_1", "item": ITEM, "obligation": "obl_000000000001"}))
    with sqlite3.connect(os.environ["MSG_DB_PATH"]) as c:
        body = c.execute("SELECT body FROM messages WHERE id=?", (mid,)).fetchone()[0]
    # One return path (ARTURO-V3 P0.4): the answer goes on the dispatch message, never another seat's inbox.
    assert "Obligation: obl_000000000001." in body and "msg_store.py reply --message-id" in body
    assert "intake-dev" not in body and "Reply to: postcall-dev." not in body
