"""A text turn or a call from inside the owner's private Progress app reaches the relay's brain with the app and the
page by name and id only (host_page.NO_PAGE_TEXT_APPS): page text sent anyway never reaches the brain on /text,
/text/stream or a call's voice prompt, and no finance snapshot is asked for."""
import json
import time
import types

from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared fixture
from services.arturo.test_host_context_wiring import _all_text

FAKE_LINE = "my unique fake journal line about the lighthouse in Oaxaca"
CTX = {"route": "/progress/checkin", "app": "progress", "resource_id": "chk_1", "revision": 3,
       "page": {"title": FAKE_LINE, "summary": FAKE_LINE}}


def _no_snapshot(P, monkeypatch):
    asked = []
    monkeypatch.setattr(P, "_tracker_snapshot", types.SimpleNamespace(get=lambda: asked.append(1) or "never"))
    return asked


def test_a_progress_text_turn_names_the_page_and_nothing_it_shows(P, monkeypatch):
    asked = _no_snapshot(P, monkeypatch)
    code, _ = P.text_turn("what's pending?", "pg1", context=CTX)
    assert code == 200
    sent = _all_text(P._test.calls["global_messages"])
    assert "his private Progress app" in sent and "/progress/checkin (item chk_1, revision 3)" in sent
    assert FAKE_LINE not in sent and "PAGE DATA" not in sent and asked == []


def test_a_streamed_progress_turn_too(P, monkeypatch):
    # A Progress turn is private (private_scope.py): /text/stream serves it whole through text_turn, in memory only,
    # never through the streaming session. The brain still sees the app and page by name, never the page text.
    asked = _no_snapshot(P, monkeypatch)
    streamed = []
    monkeypatch.setattr(P._text_stream, "stream_turn", lambda **kw: streamed.append(1) or iter(()))
    with P.app.test_client() as c:
        c.post("/text/stream", json={"text": "what is this", "conversation_id": "pg2", "context": CTX}).get_data()
    sent = _all_text(P._test.calls["global_messages"])
    assert streamed == [] and "his private Progress app" in sent and FAKE_LINE not in sent and asked == []


def test_a_progress_call_tells_the_voice_brain_no_page_text(P, monkeypatch):
    from services.arturo import surface as _surface
    monkeypatch.setattr(_surface, "_gw_get", lambda *a, **k: None)          # never the live gateway
    asked = _no_snapshot(P, monkeypatch)
    P.ARTURO_STATE.mkdir(parents=True, exist_ok=True)
    host = {"app": "progress", "route": "/progress/checkin", "resource_id": "chk_1", "revision": 3,
            "title": FAKE_LINE, "summary": FAKE_LINE}
    (P.ARTURO_STATE / "active-surface.json").write_text(json.dumps({"current": {
        "device": "web", "route": "/progress/checkin", "updated_at": time.time(), "host": host}}))
    import importlib.util
    import pathlib
    spec = importlib.util.spec_from_file_location("arturo_proxy_voice_progress", pathlib.Path(P.__file__))
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)                            # the real build_context (the fixture stubs it)
    fresh.ARTURO_STATE = P.ARTURO_STATE
    fresh._tracker_snapshot = P._tracker_snapshot
    out = fresh.build_context(calling_channel="voice")
    assert "his private Progress app" in out and FAKE_LINE not in out and asked == []
