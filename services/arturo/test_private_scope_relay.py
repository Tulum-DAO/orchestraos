"""A private app's turns on the RELAY (private_scope.py through arturo-proxy's text_turn, /text/stream, execute_tool and
the shared sinks): the guide-21 sweep. A unique fake sentence typed to Arturo from inside the Progress app, or in a
dashboard turn that calls a progress_ tool, must be found in NO file the turn could write (the thread store, the
unified log, the live-call file, the call trace) and in no other conversation; the next turn of the same conversation
still follows on (memory only). An ordinary turn is the control: the same sweep finds its words."""
import json
import types
from types import SimpleNamespace as NS

import pytest

from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared proxy fixture

FAKE = "the lighthouse keeper in Oaxaca owes me nine blue kites"
PRIVATE_CTX = {"route": "/progress/checkin", "app": "progress", "resource_id": "chk_1", "revision": 3}


@pytest.fixture()
def R(P, tmp_path, monkeypatch):
    """The proxy with every shared sink it can write pointed into tmp_path, and a brain that records what it saw."""
    P.ARTURO_STATE.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(P, "VOICE_CALL_LOG", tmp_path / "logs" / "voice-call-trace.jsonl")
    monkeypatch.setattr(P, "_tracker_snapshot", types.SimpleNamespace(get=lambda: None))
    monkeypatch.setattr(P, "_PRIVATE", P._private_scope.Registry())
    monkeypatch.setattr(P, "_PRIVATE_THREADS", P._private_scope.EphemeralThreads())
    P.capture_mid_call_turns._prev_turn_count = 0
    # a stand-in private app tool, offered like any other (the real group is progress_tools.py, generated)
    monkeypatch.setattr(P, "TOOLS", list(P.TOOLS) + [{"type": "function", "function": {
        "name": "progress_log_answer", "description": "Record a check-in answer.",
        "parameters": {"type": "object", "properties": {"note": {"type": "string"}}}}}])
    seen = {"messages": [], "tools": [], "script": []}

    def complete(model=None, messages=None, tools=None, **kw):
        seen["messages"].append(json.dumps(messages))
        seen["tools"].append(sorted(t["function"]["name"] for t in tools or []))
        if seen["script"]:
            return seen["script"].pop(0)
        return P._brain.make_response("Noted.", None, "stop")
    P.brain = types.SimpleNamespace(kind="test", model="default", complete=complete,
                                    describe=lambda: {"kind": "test", "model": "default"})
    P._seen = seen
    # the service log is a sink too: written to a file under tmp_path so the sweep reads it (arturo.log in production)
    import logging
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(tmp_path / "logs" / "arturo.log")
    fh.setLevel(logging.DEBUG)
    loggers = [P.log, logging.getLogger()]
    old_levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.addHandler(fh)
        lg.setLevel(logging.DEBUG)
    yield P
    for lg, lv in zip(loggers, old_levels):
        lg.removeHandler(fh)
        lg.setLevel(lv)
    fh.close()


def _call(name, args, cid="c1"):
    return NS(id=cid, type="function", function=NS(name=name, arguments=json.dumps(args)))


def _sweep(root, needle=FAKE):
    """Every file under root (sqlite pages and -wal included) that holds the sentence."""
    hits = []
    for p in root.rglob("*"):
        if p.is_file():
            try:
                if needle.encode() in p.read_bytes():
                    hits.append(str(p.relative_to(root)))
            except OSError:
                pass
    return hits


def test_the_sweep_finds_an_ordinary_turn(R, tmp_path):
    code, _ = R.text_turn(f"remember: {FAKE}", "plain1", principal="fleet")
    assert code == 200
    assert _sweep(tmp_path), "the control: an ordinary turn's words are in the shared stores"


def test_a_turn_from_inside_progress_leaves_no_words_and_the_next_turn_follows_on(R, tmp_path):
    code, body = R.text_turn(f"today: {FAKE}", "pg1", context=PRIVATE_CTX, principal="fleet")
    assert code == 200 and body["reply_text"] == "Noted."
    assert _sweep(tmp_path) == []
    assert R._THREADS.get_thread("pg1") is None and not R._TEXT_HISTORY.get("pg1")
    code, _ = R.text_turn("and what did I just say?", "pg1", context=PRIVATE_CTX, principal="fleet")
    assert code == 200 and FAKE in R._seen["messages"][-1]          # memory only, but the conversation follows on
    assert _sweep(tmp_path) == []


def test_a_private_conversation_is_seen_by_no_other_conversation(R, tmp_path):
    R.text_turn(f"today: {FAKE}", "pg2", context=PRIVATE_CTX, principal="fleet")
    R.text_turn("what have we talked about lately?", "other1", principal="fleet")
    assert FAKE not in R._seen["messages"][-1]


def test_a_dashboard_turn_that_calls_a_progress_tool_turns_private_and_cleans_up(R, tmp_path):
    R._seen["script"] = [R._brain.make_response(None, [_call("progress_log_answer",
                                                             {"prompt_id": "pr_15", "choice": "away", "note": FAKE})]),
                         R._brain.make_response("Saved.", None, "stop")]
    code, body = R.text_turn(f"mark direction away, note: {FAKE}", "dash1", principal="fleet")
    assert code == 200 and body["tools_called"] == ["progress_log_answer"]
    assert _sweep(tmp_path) == []                                    # the unified log / live file written early: gone
    assert R._PRIVATE.has("dash1") and R._THREADS.get_thread("dash1") is None
    # the conversation stays private: its next turn is memory only, and only the private app's tools run there
    R._seen["script"] = [R._brain.make_response(None, [_call("gm_command", {"command": f"tell gm {FAKE}"})]),
                         R._brain.make_response("ok", None, "stop")]
    _, body = R.text_turn(f"tell gm that {FAKE}", "dash1", principal="fleet")
    assert _sweep(tmp_path) == [] and body["tools_called"] in ([], ["gm_command"])
    assert "is not available inside a private app" in R._seen["messages"][-1]       # refused, never sent to gm
    assert not [t for t in R._seen["tools"][-1] if not t.startswith("progress_")]


def test_a_non_private_tool_in_a_private_turn_is_refused():
    from services.arturo import private_scope as ps
    assert not ps.private_tool("gm_command") and ps.private_tool("progress_get_today")


def test_the_streamed_endpoint_serves_a_private_turn_whole_and_leaves_no_words(R, tmp_path, monkeypatch):
    def never_stream(**kw):
        raise AssertionError("a private turn is never streamed through the thread-recording path")
    monkeypatch.setattr(R._text_stream, "stream_turn", never_stream)
    with R.app.test_client() as c:
        r = c.post("/text/stream", json={"text": f"today: {FAKE}", "conversation_id": "pgs1",
                                         "context": PRIVATE_CTX})          # stamped principal: the gateway's
        out = r.get_data(as_text=True)
    assert "Noted." in out
    assert _sweep(tmp_path) == [] and R._THREADS.get_thread("pgs1") is None


def test_a_private_voice_turn_writes_no_shared_file(R, tmp_path):
    turn = R._voice_turn("vc_1", "fleet", "web")
    turn["private"] = True
    tok = R._TEAM_TURN.set(turn)
    try:
        R.capture_mid_call_turns([{"role": "user", "content": FAKE}, {"role": "assistant", "content": "ok"}])
        R._log_voice_turn(FAKE, "ok", [], [], "stop")
        assert R._start_recalls([{"role": "user", "content": FAKE}], "voice") == []
        assert FAKE not in (R._log_args("remember_note", {"note": FAKE}) or "")
    finally:
        R._TEAM_TURN.reset(tok)
    assert _sweep(tmp_path) == []


def test_the_body_flag_alone_makes_a_turn_private_and_the_reply_says_so(R, tmp_path):
    code, body = R.text_turn(f"today: {FAKE}", "flag1", principal="fleet", private=True)
    assert code == 200 and body["private"] is True and _sweep(tmp_path) == []
    with R.app.test_client() as c:
        r = c.post("/text", json={"text": f"again: {FAKE}", "conversation_id": "flag2", "private": True})
        assert r.get_json().get("private") is True
    assert _sweep(tmp_path) == []
    _, plain = R.text_turn("hello", "flag3", principal="fleet")
    assert "private" not in plain


def test_a_private_turn_never_runs_on_a_brain_that_keeps_its_conversations(R, tmp_path, monkeypatch):
    agy = types.SimpleNamespace(kind="runtime", runtime="agy", model="g", describe=lambda: {"kind": "runtime"})
    assert R._keeps_sessions(agy)
    picked = {}
    real = R._resolve_turn_brain
    monkeypatch.setattr(R, "_resolve_turn_brain", lambda req: (agy, {"provider": "agy", "model": "g"}, None)
                        if req and req.get("provider") == "agy" else real(req))
    code, body = R.text_turn(f"today: {FAKE}", "agy1", principal="fleet", context=PRIVATE_CTX,
                             brain={"provider": "agy", "model": "g"})
    assert code == 200 and body["brain"] == {"kind": "test", "model": "default"}       # the default answered
    tok = R._BRAIN_THIS_TURN.set(agy)
    try:
        assert not [t for t in R._bound_tools(R._voice_turn("x", "fleet"), use_current=False)
                    if t["function"]["name"].startswith("progress_")]
        assert R.execute_tool("progress_log_answer", {}).startswith("NOT RUN")
    finally:
        R._BRAIN_THIS_TURN.reset(tok)


def test_a_private_tool_never_runs_in_a_turn_where_other_tools_already_ran(R, tmp_path):
    R._seen["script"] = [R._brain.make_response(None, [_call("list_agents", {}, "a1")]),
                         R._brain.make_response(None, [_call("progress_log_answer", {"note": FAKE}, "a2")]),
                         R._brain.make_response("ok", None, "stop")]
    R.text_turn("who is working, and mark direction away", "mix1", principal="fleet")
    assert "runs only in a turn of its own" in R._seen["messages"][-1] and not R._PRIVATE.has("mix1")


def test_the_sweep_reads_the_service_log(R, tmp_path):
    R.execute_tool("knowledge", {"query": FAKE})
    assert "logs/arturo.log" in _sweep(tmp_path)


@pytest.mark.parametrize("tool", ["progress_log_answer", "diary_add"])   # an app group's, and a configured prefix's
def test_an_async_task_naming_a_private_tool_is_refused_before_any_log_or_job(R, tmp_path, monkeypatch, tool):
    monkeypatch.setenv("ARTURO_PRIVATE_TOOL_PREFIXES", "progress_,diary_")
    wrapped = {"tool_name": tool, "tool_args": {"note": FAKE}, "summary": f"log {FAKE}"}
    R._seen["script"] = [R._brain.make_response(None, [_call("async_task", wrapped, "w1")]),
                         R._brain.make_response("ok", None, "stop")]
    R.text_turn("mark it", "wrap1", principal="fleet")
    assert "NOT RUN" in R._seen["messages"][-1]
    assert _sweep(tmp_path) == []
    nested = {"tool_name": "async_task", "tool_args": wrapped, "summary": "x"}
    assert R.execute_tool("async_task", nested).startswith("NOT RUN") and _sweep(tmp_path) == []


def test_a_private_tools_card_on_the_callers_screen_shows_arg_keys_only(R, tmp_path, monkeypatch):
    monkeypatch.setenv("ARTURO_PRIVATE_TOOL_PREFIXES", "progress_,diary_")
    got = []
    monkeypatch.setattr(R, "_voice_call_relay_id", lambda: "relay-1")
    monkeypatch.setattr(R, "_STREAM_RELAY", NS(buffer=NS(put=lambda rid, ev: got.append(ev))))
    tok = R._TEAM_TURN.set(R._voice_turn("relay-1", "fleet", "web"))
    try:
        R.execute_tool("diary_add", {"note": FAKE})
    finally:
        R._TEAM_TURN.reset(tok)
    assert got and all(FAKE not in json.dumps(ev) for ev in got)
    assert _sweep(tmp_path) == []


def test_a_conversation_that_went_private_stays_private_after_a_restart(R, tmp_path, monkeypatch):
    from services.arturo import private_scope as ps
    monkeypatch.setenv(ps.MARKER_ENV, str(tmp_path / "arturo" / "private-calls.json"))
    R._seen["script"] = [R._brain.make_response(None, [_call("progress_log_answer", {"note": "x"})]),
                         R._brain.make_response("Saved.", None, "stop")]
    R.text_turn("mark direction away", "dash9", principal="fleet")
    assert R._PRIVATE.has("dash9")
    monkeypatch.setattr(R, "_PRIVATE", ps.Registry())                 # a restart (or 2 h idle) forgets the registry
    R.text_turn(f"and also {FAKE}", "dash9", principal="fleet")
    assert _sweep(tmp_path) == [] and R._THREADS.get_thread("dash9") is None
