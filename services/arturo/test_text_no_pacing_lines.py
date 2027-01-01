"""RED-first: a typed turn's reply is the answer alone, never the pacing lines spoken while a tool ran.

A non-streaming completion joins every chunk generate() yields into one reply, so the voice pacing lines
("Working on it — look_at_image is running.", "One sec.") landed in reply_text ahead of the answer and were saved in
the thread (12-12 23:17, and the owner's own thread 11-25). The owner's rule: the answer first, no narrated preamble.
They are for a live stream only; a turn served whole never says them.
"""
import json
import time
import types

from services.arturo.brain import make_response, _tool_call
from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared fixture


def _brain(P, rounds, answer):
    calls = {"n": 0}

    def complete(model=None, messages=None, **kw):
        calls["n"] += 1
        if calls["n"] <= rounds:
            return make_response(None, [_tool_call("look_at_image", {"n": calls["n"]})])
        return make_response(answer, None, "stop")

    P.brain = types.SimpleNamespace(kind="test", model="default", complete=complete,
                                    describe=lambda: {"kind": "test", "model": "default"})


def _fast_heartbeat(P, monkeypatch):
    real = P._voice_guards.ToolHeartbeat
    monkeypatch.setattr(P._voice_guards, "ToolHeartbeat",
                        lambda names, **kw: real(names, **{**kw, "interval_s": 0.1}))
    monkeypatch.setattr(P, "_filler_allowed", lambda now: True)


def _slow_tool(P, monkeypatch, secs=0.6):
    def run(name, args, user_turns=None):
        time.sleep(secs)
        return "recorded $12.34"
    monkeypatch.setattr(P, "execute_tool", run)


def test_a_typed_turn_with_a_slow_tool_replies_with_the_answer_alone(P, monkeypatch):
    _brain(P, 1, "I recorded $12.34 under TEST Cash App.")
    _fast_heartbeat(P, monkeypatch)
    _slow_tool(P, monkeypatch)
    code, body = P.text_turn("log this receipt", "c-hb")
    assert code == 200
    assert body["reply_text"] == "I recorded $12.34 under TEST Cash App.", body["reply_text"]


def _live_stream_text(P):
    with P.app.test_client() as c:
        r = c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "log it"}], "stream": True},
                   headers={"X-Arturo-Internal": P._INTERNAL_NONCE})
        return "".join(json.loads(l[6:])["choices"][0]["delta"].get("content", "")
                       for l in r.get_data(as_text=True).splitlines()
                       if l.startswith("data: ") and "[DONE]" not in l)


def test_a_live_voice_stream_speaks_the_answer_and_no_canned_line(P, monkeypatch):
    """The owner's rule (2027-01-01 call vc_f980737b1b77fbfa): a real, grounded reply or silence until there is one.
    "Working on it — agent_message is running." and the round-start fillers were canned acks he heard instead."""
    monkeypatch.delenv("ARTURO_VOICE_PACING", raising=False)
    _brain(P, 2, "Done.")
    _fast_heartbeat(P, monkeypatch)
    _slow_tool(P, monkeypatch)
    text = _live_stream_text(P)
    assert text.strip() == "Done.", text


def test_voice_pacing_comes_back_only_when_switched_on(P, monkeypatch):
    monkeypatch.setenv("ARTURO_VOICE_PACING", "1")                      # the rollback switch
    _brain(P, 1, "Done.")
    _fast_heartbeat(P, monkeypatch)
    _slow_tool(P, monkeypatch)
    text = _live_stream_text(P)
    assert any(p in text for p in P._voice_guards.HEARTBEAT_PREFIXES), text
    assert text.rstrip().endswith("Done.")


def test_a_stream_read_whole_asks_for_no_pacing_lines(P, monkeypatch):
    """The GPT-Live delegate posts stream=True but joins the body into one answer (and posts it after a hang-up)."""
    _brain(P, 1, "Done.")
    _fast_heartbeat(P, monkeypatch)
    _slow_tool(P, monkeypatch)
    with P.app.test_client() as c:
        r = c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "log it"}], "stream": True,
                                                 "pace": False},
                   headers={"X-Arturo-Internal": P._INTERNAL_NONCE})
        text = P._sse_text(r.get_data(as_text=True))
    assert text == "Done.", text


def test_the_gpt_live_delegate_asks_for_no_pacing_lines(P, monkeypatch):
    sent = {}

    class R:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return b"data: [DONE]\n"

    def fake_urlopen(req, timeout=None):
        sent.update(json.loads(req.data))
        return R()
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    P._openai_post_loopback("cid-1", [{"role": "user", "content": "hi"}])
    assert sent["stream"] is True and sent["pace"] is False
