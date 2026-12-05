"""RED-first (replay of a 12-04 after-call ask, 2026-12-05): the text brain (Gemini through its OpenAI-compatible
API) called pipeline_status, the tool ran, and the follow-up round was refused with HTTP 400 "Function call is
missing a thought_signature in functionCall parts". The tool call came back with extra_content (the signature);
the follow-up rebuilt the assistant message without it. A tool call's extra_content must go back unchanged; a
provider that sends none gets the message exactly as before."""
import importlib.util
import pathlib

from services.arturo.test_answered_final_extension import _deltas

GREET = {"role": "assistant", "content": "Hey, Arturo here, what do you need?"}
SIG = {"google": {"thought_signature": "sig-abc"}}


def _load(monkeypatch, tmp_path, extra):
    monkeypatch.setenv("ARTURO_VOICE_CALLS_DIR", str(tmp_path / "vc"))
    spec = importlib.util.spec_from_file_location(
        "arturo_proxy_sig", pathlib.Path("services/arturo/arturo-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod._REQ_GUARD, "is_duplicate", lambda *a, **k: False)
    monkeypatch.setattr(mod, "execute_tool", lambda name, args, user_turns=None: "WhatsApp intake is running.")
    seen = []

    class _Fn:
        name = "read_screen_context"
        arguments = "{}"

    class _TC:
        id = "tc1"
        type = "function"
        function = _Fn()
        model_extra = {"extra_content": extra} if extra is not None else {}

    def complete(**kw):
        seen.append(kw)
        first = len(seen) == 1

        class _Msg:
            tool_calls = [_TC()] if first else None
            content = None if first else "Yes, it is running."

        class _Choice:
            finish_reason = "tool_calls" if first else "stop"
            message = _Msg()

        class _Resp:
            choices = [_Choice()]
        return _Resp()

    monkeypatch.setattr(mod.brain, "complete", complete)
    monkeypatch.setattr(mod, "BEARER_TOKEN", "test-bearer")
    return mod, seen


def _ask(mod):
    r = mod.app.test_client().post(
        "/v1/chat/completions?custom_session_id=CIDSIG",
        json={"messages": [GREET, {"role": "user", "content": "Is WhatsApp intake still running?"}]},
        headers={"Authorization": f"Bearer {mod.BEARER_TOKEN}"}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
    return "".join(_deltas(r.get_data(as_text=True)))


def _sent_tool_calls(seen):
    return [tc for m in seen[1]["messages"] if m.get("role") == "assistant" for tc in (m.get("tool_calls") or [])]


def test_follow_up_carries_the_signature(monkeypatch, tmp_path):
    mod, seen = _load(monkeypatch, tmp_path, SIG)
    assert _ask(mod).strip() == "Yes, it is running."
    tcs = _sent_tool_calls(seen)
    assert tcs and tcs[0]["extra_content"] == SIG, tcs


def test_no_signature_no_extra_key(monkeypatch, tmp_path):
    mod, seen = _load(monkeypatch, tmp_path, None)
    _ask(mod)
    tcs = _sent_tool_calls(seen)
    assert tcs and tcs[0] == {"id": "tc1", "type": "function",
                              "function": {"name": "read_screen_context", "arguments": "{}"}}, tcs


def test_helper_reads_attribute_or_model_extra(monkeypatch, tmp_path):
    mod, _ = _load(monkeypatch, tmp_path, None)

    class _Fn:
        name = "gm_command"
        arguments = '{"prompt": "x"}'

    class _Attr:
        id = "t2"
        function = _Fn()
        extra_content = SIG

    assert mod._tool_call_msg(_Attr())["extra_content"] == SIG
    assert "extra_content" not in mod._tool_call_msg(type("_N", (), {"id": "t3", "function": _Fn()})())
