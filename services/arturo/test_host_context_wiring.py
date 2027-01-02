"""A turn or call made from inside the finance tracker reaches the brain with the app, the page and what it shows
(host_page.py) on every path of the relay side: /text, /text/stream, and the voice prompt of a call. The dashboard's
own turns are unchanged."""
import json
import time
import types

from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared fixture

CTX = {"route": "/spending-tracker/bills", "entityKind": "spending-tracker", "app": "spending-tracker",
       "widgetRoute": "/spending-tracker",
       "page": {"title": "Spending · Recurring bills & payouts", "summary": "November 2026: bills paid $900.00 of $2,400.00."}}


def _all_text(messages):
    return "\n".join(str(m.get("content") or "") for m in messages or [])


def test_a_tracker_text_turn_tells_the_brain_where_they_are(P, monkeypatch):
    monkeypatch.setattr(P, "_tracker_snapshot", types.SimpleNamespace(get=lambda: "This month (2026-11): income $1.00."))
    code, _ = P.text_turn("what's left to pay?", "ct1", context=CTX)
    assert code == 200
    sent = _all_text(P._test.calls["global_messages"])
    assert "OPERATOR'S APP: the operator is in his finance tracker app" in sent
    assert 'on its "Spending · Recurring bills & payouts" page (/spending-tracker/bills)' in sent
    assert "November 2026: bills paid $900.00 of $2,400.00.\nEND OF PAGE DATA" in sent
    assert "income $1.00.\nEND OF FINANCE DATA" in sent
    assert "[Context: route=/spending-tracker/bills" in sent
    # the page data is the turn's context only: the stored message is the operator's words
    assert P._THREADS.get_thread("ct1")["turns"][0]["content"] == "what's left to pay?"


def test_a_dashboard_turn_is_unchanged(P, monkeypatch):
    asked = []
    monkeypatch.setattr(P, "_tracker_snapshot", types.SimpleNamespace(get=lambda: asked.append(1)))
    P.text_turn("hi", "ct2", context={"route": "/approvals", "entityKind": "approvals"})
    sent = _all_text(P._test.calls["global_messages"])
    assert "OPERATOR'S APP" not in sent and asked == []


def test_a_streamed_tracker_turn_carries_it_too(P, monkeypatch):
    monkeypatch.setattr(P, "_tracker_snapshot", types.SimpleNamespace(get=lambda: None))
    seen = {}

    def fake_stream_turn(**kw):
        seen["messages"] = kw["messages"]
        yield {"event": "turn.end", "data": {"turn_id": "t", "conversation_id": "cs1", "reply_text": "ok",
                                             "tools_called": [], "brain": {}}}
    monkeypatch.setattr(P._text_stream, "stream_turn", fake_stream_turn)
    with P.app.test_client() as c:
        c.post("/text/stream", json={"text": "what is this", "conversation_id": "cs1", "context": CTX}).get_data()
    sent = _all_text(seen["messages"])
    assert "OPERATOR'S APP" in sent and "END OF PAGE DATA" in sent and "FINANCE DATA" not in sent


def test_a_tracker_call_tells_the_voice_brain(P, monkeypatch, tmp_path):
    from services.arturo import surface as _surface
    monkeypatch.setattr(_surface, "_gw_get", lambda *a, **k: None)          # never the live gateway
    monkeypatch.setattr(P, "_tracker_snapshot", types.SimpleNamespace(get=lambda: "Next 14 days: unpaid bills $1,500.00."))
    P.ARTURO_STATE.mkdir(parents=True, exist_ok=True)
    host = {"app": "spending-tracker", "route": "/spending-tracker/home", "title": "Spending · Home",
            "summary": "Balance now $8,000.00."}
    (P.ARTURO_STATE / "active-surface.json").write_text(json.dumps({"current": {
        "device": "web", "route": "/spending-tracker/home", "updated_at": time.time(), "host": host}}))
    import importlib.util
    import pathlib
    spec = importlib.util.spec_from_file_location("arturo_proxy_voice", pathlib.Path(P.__file__))
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    fresh.ARTURO_STATE = P.ARTURO_STATE
    fresh._tracker_snapshot = P._tracker_snapshot
    out = fresh.build_context(calling_channel="voice")
    assert "OPERATOR'S SCREEN" not in out                # screen-context P2: no install-wide screen line in a voice prompt
    assert 'on its "Spending · Home" page' in out and "Balance now $8,000.00.\nEND OF PAGE DATA" in out
    assert "unpaid bills $1,500.00.\nEND OF FINANCE DATA" in out
    assert "OPERATOR'S APP" not in fresh.build_context(calling_channel="text")
