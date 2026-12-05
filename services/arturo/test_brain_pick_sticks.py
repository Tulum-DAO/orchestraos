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


# ---- the install's default brain for TYPED turns (ARTURO_TEXT_DEFAULT_BRAIN) ------------------------------------
# A typed turn with no pick runs on it through the same per-turn path a pick uses, but it is not a pick: the thread
# keeps no brain for it. Voice, the after-call answer and the canary (text_turn called directly) are untouched.

TERRA = {"provider": "codex", "model": "gpt-5.6-terra"}


def test_parse_brain_spec(P):  # noqa: F811
    assert P._parse_brain_spec("claude:opus") == {"provider": "claude", "model": "opus"}
    assert P._parse_brain_spec(" codex ") == {"provider": "codex", "model": ""}
    assert P._parse_brain_spec("") is None and P._parse_brain_spec(None) is None


def test_a_typed_turn_with_no_pick_answers_on_the_text_default(P):  # noqa: F811
    P._TEXT_DEFAULT = TERRA
    r = _post(P, {"text": "hi", "conversation_id": "d"})
    assert r.get_json()["reply_text"] == "from the chosen brain"
    t = P._THREADS.get_thread("d")
    assert t["last_brain"] is None                                   # not a pick
    assert t["turns"][-1]["brain"]["provider"] == "codex"            # but the reply says who wrote it


def test_an_explicit_default_pick_also_answers_on_the_text_default(P):  # noqa: F811
    P._TEXT_DEFAULT = TERRA
    r = _post(P, {"text": "hi", "conversation_id": "d", "brain": None})
    assert r.get_json()["reply_text"] == "from the chosen brain"


def test_a_pick_still_wins_over_the_text_default(P):  # noqa: F811
    P._TEXT_DEFAULT = TERRA
    r = _post(P, {"text": "hi", "conversation_id": "d", "brain": {"provider": "claude", "model": ""}})
    assert r.get_json()["reply_text"] == "from the chosen brain"
    assert not any("--model=gpt-5.6-terra" in argv for argv in P._test.calls["runner"])


def test_an_unavailable_text_default_falls_back_to_the_install_default_and_says_so(P, caplog):  # noqa: F811
    P._TEXT_DEFAULT = TERRA
    P._test.pool(P._test.ok_runner, authed=("claude",))              # codex not logged in
    r = _post(P, {"text": "hi", "conversation_id": "d"})
    assert r.get_json()["reply_text"] == "from the default brain"
    assert "TEXT-DEFAULT-FALLBACK" in caplog.text


def test_text_turn_called_directly_keeps_the_install_default(P):  # noqa: F811
    P._TEXT_DEFAULT = TERRA                                          # the canary and the after-call answer
    code, body = P.text_turn("hi", "d2", record=False)
    assert code == 200 and body["reply_text"] == "from the default brain"


def test_prewarm_with_no_pick_warms_the_text_default(P):  # noqa: F811
    P._TEXT_DEFAULT = TERRA
    seen = []
    P._text_default_brain, real = (lambda: seen.append(1) or real()), P._text_default_brain
    with P.app.test_client() as c:
        c.post("/text/prewarm", json={"conversation_id": "w"})
    assert seen == [1]


# ---- the pick kept on the server, per principal (a browser drops localStorage after days away) ------------------

from services.arturo import brain_picks  # noqa: E402


def _saved(P):  # noqa: F811
    return brain_picks.get(P.ARTURO_STATE, P._thread_key(None))


def test_a_typed_turn_that_names_a_brain_saves_it_as_the_pick(P):  # noqa: F811
    _post(P, {"text": "hi", "conversation_id": "s", "brain": TERRA})
    assert _saved(P) == TERRA


def test_a_typed_default_pick_clears_the_saved_pick(P):  # noqa: F811
    _post(P, {"text": "hi", "conversation_id": "s", "brain": TERRA})
    _post(P, {"text": "default now", "conversation_id": "s", "brain": None})
    assert _saved(P) is None


def test_a_turn_with_no_brain_field_answers_on_the_saved_pick_and_leaves_it(P):  # noqa: F811
    _post(P, {"text": "hi", "conversation_id": "s", "brain": TERRA})
    P._test.calls["runner"].clear()
    r = _post(P, {"text": "from the phone", "conversation_id": "s2"})
    assert r.get_json()["reply_text"] == "from the chosen brain"
    assert any("--model=gpt-5.6-terra" in argv for argv in P._test.calls["runner"])
    assert _saved(P) == TERRA


def test_an_unusable_saved_pick_falls_back_to_the_text_default_and_says_so(P, caplog):  # noqa: F811
    brain_picks.save(P.ARTURO_STATE, P._thread_key(None), TERRA)
    P._test.pool(P._test.ok_runner, authed=("claude",))              # codex logged out since
    r = _post(P, {"text": "hi", "conversation_id": "s"})
    assert r.get_json()["reply_text"] == "from the default brain"
    assert "SAVED-PICK-FALLBACK" in caplog.text


def test_the_thread_list_hands_the_saved_pick_back(P):  # noqa: F811
    with P.app.test_client() as c:
        assert c.get("/threads").get_json()["brain_pick"] is None
    _post(P, {"text": "hi", "conversation_id": "s", "brain": TERRA})
    with P.app.test_client() as c:
        assert c.get("/threads").get_json()["brain_pick"] == TERRA


def test_prewarm_never_saves_a_pick(P):  # noqa: F811
    with P.app.test_client() as c:
        c.post("/text/prewarm", json={"conversation_id": "w", "brain": TERRA})
    assert _saved(P) is None


def test_health_names_the_typed_turn_default(P):  # noqa: F811
    P._TEXT_DEFAULT = {"provider": "claude", "model": "opus"}
    with P.app.test_client() as c:
        assert c.get("/health").get_json()["text_default"] == {"provider": "claude", "model": "opus"}
    P._TEXT_DEFAULT = None
    with P.app.test_client() as c:
        assert c.get("/health").get_json()["text_default"] is None


def test_brain_picks_store_roundtrip_and_bad_file(tmp_path):
    assert brain_picks.get(tmp_path, "fleet") is None
    assert brain_picks.save(tmp_path, "fleet", {"provider": "claude", "model": "opus"})
    assert brain_picks.get(tmp_path, "fleet") == {"provider": "claude", "model": "opus"}
    assert brain_picks.get(tmp_path, "device:x") is None
    assert brain_picks.save(tmp_path, "fleet", None) and brain_picks.get(tmp_path, "fleet") is None
    (tmp_path / brain_picks.FILENAME).write_text("not json")
    assert brain_picks.get(tmp_path, "fleet") is None


def test_a_pick_made_in_the_picker_is_saved_without_a_turn(P):  # noqa: F811
    # The owner picks a brain and leaves for days without typing: the picker's prewarm carries save_pick.
    with P.app.test_client() as c:
        c.post("/text/prewarm", json={"conversation_id": "w", "brain": TERRA, "save_pick": True})
    assert _saved(P) == TERRA
    with P.app.test_client() as c:
        c.post("/text/prewarm", json={"conversation_id": "w", "brain": None, "save_pick": True})
    assert _saved(P) is None


def test_a_bad_brain_in_a_pick_save_is_refused_and_saves_nothing(P):  # noqa: F811
    with P.app.test_client() as c:
        r = c.post("/text/prewarm", json={"conversation_id": "w", "brain": {"provider": "nope", "model": ""},
                                          "save_pick": True})
    assert r.status_code == 400 and _saved(P) is None
