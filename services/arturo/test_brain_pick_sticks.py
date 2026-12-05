"""RED-first: a turn that names no brain never erases the brain a thread remembers.

The dashboard restores a thread's `last_brain` when the pill reopens it. A surface that sends no `brain` field at all
(the phone app, any client that does not pick) recorded '' over the operator's pick, so the thread forgot it. Only an
explicit default pick (`"brain": null` on the wire) clears it now; a missing field leaves it as it was.
"""
from services.arturo.test_text_turn_brain import P  # noqa: F401  (the fixture)
from services.arturo.thread_store import ThreadStore

OPUS = {"provider": "claude", "model": "opus"}


def test_store_keeps_last_brain_when_the_turn_said_nothing(tmp_path):
    s = ThreadStore(tmp_path / "threads.db")
    assert s.record_turn("t", "hi", "a", brain=OPUS)
    assert s.record_turn("t", "again", "b", brain=None, keep_last_brain=True)
    assert s.get_thread("t")["last_brain"] == OPUS


def test_store_an_explicit_default_still_clears_it(tmp_path):
    s = ThreadStore(tmp_path / "threads.db")
    assert s.record_turn("t", "hi", "a", brain=OPUS)
    assert s.record_turn("t", "again", "b", brain=None)
    assert s.get_thread("t")["last_brain"] is None


def test_store_a_new_thread_that_said_nothing_starts_on_no_brain(tmp_path):
    s = ThreadStore(tmp_path / "threads.db")
    assert s.record_turn("t", "hi", "a", brain=None, keep_last_brain=True)
    assert s.get_thread("t")["last_brain"] is None


def _post(P, body):  # noqa: F811
    with P.app.test_client() as c:
        r = c.post("/text", json=body)
    assert r.status_code == 200, r.get_json()
    return r


def test_route_a_send_with_no_brain_field_keeps_the_pick(P):  # noqa: F811
    _post(P, {"text": "hi", "conversation_id": "c", "brain": {"provider": "codex", "model": ""}})
    _post(P, {"text": "from the phone", "conversation_id": "c"})
    assert P._THREADS.get_thread("c")["last_brain"] == {"provider": "codex", "model": ""}


def test_route_an_explicit_null_brain_is_a_default_pick_and_clears_it(P):  # noqa: F811
    _post(P, {"text": "hi", "conversation_id": "c", "brain": {"provider": "codex", "model": ""}})
    r = _post(P, {"text": "back to default", "conversation_id": "c", "brain": None})
    assert r.get_json()["reply_text"] == "from the default brain"
    assert P._THREADS.get_thread("c")["last_brain"] is None
