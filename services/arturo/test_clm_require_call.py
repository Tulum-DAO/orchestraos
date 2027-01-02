"""RED-first: with ARTURO_CLM_REQUIRE_CALL=1 the proxy answers an ElevenLabs custom-LLM callback only when it
names a LIVE relay call (defense in depth after the agent went private: a leaked agent or a direct session can
never reach the brain). Refused = HTTP 403 + CLM-REFUSED log, and the brain is never called. Hume/GPT-Live relay
callbacks (custom_session_id), in-process turns and X-Arturo-Test probes are not ElevenLabs callbacks: unchanged.
Flag off (default): today's behaviour."""
import importlib.util
import logging
import pathlib

GREET = {"role": "assistant", "content": "Hi, Arturo here."}
ASK = {"role": "user", "content": "What is on my plate today?"}


def _load(monkeypatch, tmp_path, seen):
    monkeypatch.setenv("ARTURO_VOICE_CALLS_DIR", str(tmp_path / "vc"))
    spec = importlib.util.spec_from_file_location("arturo_proxy_req", pathlib.Path("services/arturo/arturo-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _Msg:
        tool_calls = None
        content = "Here is what is on your plate."

    class _Choice:
        finish_reason = "stop"
        message = _Msg()

    class _Resp:
        choices = [_Choice()]

    monkeypatch.setattr(mod.brain, "complete", lambda **kw: (seen.append(kw["messages"]), _Resp())[1])
    monkeypatch.setattr(mod, "BEARER_TOKEN", "test-bearer")
    monkeypatch.setattr(mod._REQ_GUARD, "is_duplicate", lambda *a, **k: False)

    class _Relay:
        live = {"live-call-1"}

        def resolve(self, cid):
            return cid if cid in self.live else None

        def sole_live(self):
            return None

        def replay_block(self, cid):
            return ""

        def surface(self, cid):
            return None
    monkeypatch.setattr(mod, "_STREAM_RELAY", _Relay())
    return mod


def _post(mod, body, query="", headers=None):
    c = mod.app.test_client()
    h = {"Authorization": "Bearer test-bearer", "X-Forwarded-Host": "funnel.example"}
    h.update(headers or {})
    return c.post("/v1/chat/completions" + query, json=body, headers=h, environ_base={"REMOTE_ADDR": "127.0.0.1"})


def test_flag_on_refuses_a_callback_that_names_no_live_call(monkeypatch, tmp_path, caplog):
    seen = []
    mod = _load(monkeypatch, tmp_path, seen)
    monkeypatch.setenv("ARTURO_CLM_REQUIRE_CALL", "1")
    with caplog.at_level(logging.WARNING, logger="custom-llm"):
        r = _post(mod, {"messages": [GREET, ASK]})                                   # a direct session: no id
        r2 = _post(mod, {"messages": [GREET, ASK], "system__conversation_id": "not-ours"})
    assert r.status_code == 403 and r2.status_code == 403
    assert seen == []                                                                 # the brain never ran
    assert sum("CLM-REFUSED" in rec.getMessage() for rec in caplog.records) == 2


def test_flag_on_answers_a_callback_of_a_live_relay_call(monkeypatch, tmp_path):
    seen = []
    mod = _load(monkeypatch, tmp_path, seen)
    monkeypatch.setenv("ARTURO_CLM_REQUIRE_CALL", "1")
    r = _post(mod, {"messages": [GREET, ASK], "system__conversation_id": "live-call-1"})
    assert r.status_code == 200 and len(seen) == 1


def test_flag_on_leaves_relay_vendor_callbacks_and_probes_alone(monkeypatch, tmp_path):
    seen = []
    mod = _load(monkeypatch, tmp_path, seen)
    monkeypatch.setenv("ARTURO_CLM_REQUIRE_CALL", "1")
    assert _post(mod, {"messages": [GREET, ASK]}, query="?custom_session_id=live-call-1").status_code == 200
    assert _post(mod, {"messages": [GREET, ASK]}, headers={"X-Arturo-Test": "1"}).status_code == 200
    assert len(seen) == 2


def test_flag_off_answers_as_today(monkeypatch, tmp_path):
    seen = []
    mod = _load(monkeypatch, tmp_path, seen)
    monkeypatch.delenv("ARTURO_CLM_REQUIRE_CALL", raising=False)
    assert _post(mod, {"messages": [GREET, ASK]}).status_code == 200 and len(seen) == 1


def test_flag_on_refuses_even_when_no_relay_runs(monkeypatch, tmp_path, caplog):
    # Fail closed: with no relay in this process there is no live relay call, so no ElevenLabs callback is answered.
    seen = []
    mod = _load(monkeypatch, tmp_path, seen)
    monkeypatch.setattr(mod, "_STREAM_RELAY", None)
    monkeypatch.setenv("ARTURO_CLM_REQUIRE_CALL", "1")
    with caplog.at_level(logging.WARNING, logger="custom-llm"):
        r = _post(mod, {"messages": [GREET, ASK], "system__conversation_id": "live-call-1"})
    assert r.status_code == 403 and seen == []
    assert any("CLM-REFUSED" in rec.getMessage() for rec in caplog.records)


def test_a_refused_callback_leaves_no_caller_conversation_behind(monkeypatch, tmp_path):
    # The refusal comes before any state is set, and a keep-alive thread's previous caller conversation does not
    # survive into it either: the refused request ends with no caller conversation at all.
    seen = []
    mod = _load(monkeypatch, tmp_path, seen)
    monkeypatch.setenv("ARTURO_CLM_REQUIRE_CALL", "1")
    tok = mod._CALLER_CONV.set("previous-call")
    try:
        r = _post(mod, {"messages": [GREET, ASK], "system__conversation_id": "not-ours"})
        assert r.status_code == 403
        assert mod._CALLER_CONV.get() is None
    finally:
        mod._CALLER_CONV.reset(tok)
