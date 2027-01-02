"""The postcall leg of the one return path (ARTURO-V3 P0.4, R32).

A dispatch for a register row asks the seat to answer on the dispatch message itself (accept / reject /
delivered <pointer>), which is the mailbox the collector reads. It never names another seat's inbox (it used
to say "reply to intake-dev" while collect_replies read postcall-dev). Fixtures only."""
from postcall import effects
from postcall.effects import Effect


def _dispatch_body(monkeypatch, **payload):
    seen = {}
    live = effects.Live.__new__(effects.Live)
    monkeypatch.setattr(live, "_message", lambda effect, to, t, subject, body: seen.update(body=body) or "msg_1")
    item = {"text": "Dana gets the venue shortlist", "counterpart": "Dana Reyes", "due_source": "stated",
            "quote": "I will send the shortlist", "citation": "[02:10]"}
    live._send_dispatch(Effect("dispatch:cmt_1", "dispatch", {
        "seat": "seat-alpha", "decision_src": "apr_synthetic", "agent_work": "draft the venue shortlist",
        "item": item, **payload}))
    return seen["body"]


def test_a_register_dispatch_asks_for_the_answer_on_the_dispatch_message(monkeypatch):
    body = _dispatch_body(monkeypatch, obligation="obl_synthetic", attempt="att_synthetic")
    assert "intake-dev" not in body
    assert "msg_store.py reply --message-id" in body
    assert "accept" in body and "reject" in body and "delivered" in body
    assert "att_synthetic" in body


def test_a_dispatch_with_no_register_row_still_replies_on_the_message(monkeypatch):
    body = _dispatch_body(monkeypatch)
    assert "intake-dev" not in body and "msg_store.py reply --message-id" in body
