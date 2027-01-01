"""RED-first: the warm voice CLI wired into chat_completions (ARTURO_VOICE_WARM).

An ElevenLabs-shaped request (system__conversation_id in the body) goes through the real handler:
its guards, its tool loop, its ledgers. The brain is a RuntimeBrain whose runner records every COLD
call; the warm pool spawns voice_warm_fakes.FakeCLI. Nothing spawns a real `claude`.
"""
import importlib.util
import json
import pathlib
import re
import threading
import time

import pytest

from services.arturo.brain import RuntimeBrain
from services.arturo.test_answered_final_extension import _deltas
from services.arturo.voice_warm_fakes import Spawner, envelope
from services.arturo.warm_session import WarmPool

GREET = {"role": "assistant", "content": "Hey, Arturo here. What do you need?"}
VENDOR_SYSTEM = {"role": "system", "content": "frozen vendor prompt"}


def _load(monkeypatch, tmp_path, script=(), flag="1", cold_replies=(), tool_result="done", relay=False):
    monkeypatch.setenv("ARTURO_VOICE_CALLS_DIR", str(tmp_path / "vc"))
    if flag is None:
        monkeypatch.delenv("ARTURO_VOICE_WARM", raising=False)
    else:
        monkeypatch.setenv("ARTURO_VOICE_WARM", flag)
    if relay:
        monkeypatch.setenv("ARTURO_STREAM_RELAY", "1")
    spec = importlib.util.spec_from_file_location(
        "arturo_proxy_voice_warm", pathlib.Path("services/arturo/arturo-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod._REQ_GUARD, "is_duplicate", lambda *a, **k: False)
    cold_calls, replies = [], list(cold_replies)

    def runner(cmd, timeout):
        cold_calls.append(cmd)
        return replies.pop(0) if replies else "Cold answer."
    monkeypatch.setattr(mod, "brain", RuntimeBrain("claude", "claude-fake", runner=runner))
    sp = Spawner(list(script))
    pool = WarmPool(spawn=sp, argv_for=lambda k: [], idle_ttl_s=300, max_age_s=900, max_sessions=3, evict=False)
    monkeypatch.setattr(mod, "_VOICE_WARM", pool)
    ran = []

    def execute_tool(name, args, user_turns=None):
        ran.append((name, args))
        if isinstance(tool_result, Exception):
            raise tool_result
        return tool_result
    monkeypatch.setattr(mod, "execute_tool", execute_tool)
    monkeypatch.setattr(mod, "BEARER_TOKEN", "test-bearer")
    monkeypatch.setenv("ARTURO_VOICE_WARM_FIRST_BYTE_S", "1.0")
    monkeypatch.setenv("ARTURO_VOICE_WARM_SPAWN_FIRST_BYTE_S", "1.0")
    return mod, sp, pool, cold_calls, ran


def _post(mod, history, conv="conv_el_1", buffered=True, **extra):
    body = {"messages": [VENDOR_SYSTEM] + history, "system__conversation_id": conv, **extra}
    return mod.app.test_client().post(
        "/v1/chat/completions", json=body, buffered=buffered,
        headers={"Authorization": f"Bearer {mod.BEARER_TOKEN}"}, environ_base={"REMOTE_ADDR": "127.0.0.1"})


def _say(mod, history, **kw):
    return "".join(_deltas(_post(mod, history, **kw).get_data(as_text=True)))


def user(t):
    return {"role": "user", "content": t}


def asst(t):
    return {"role": "assistant", "content": t}


# --- the flag -----------------------------------------------------------------------------

@pytest.mark.parametrize("flag", [None, "0"])
def test_flag_off_never_touches_the_warm_path(monkeypatch, tmp_path, flag):
    mod, sp, pool, cold, _ran = _load(monkeypatch, tmp_path, flag=flag, cold_replies=["The weather is fine today."])

    def boom(*a, **k):
        raise AssertionError("VoiceWarmTurn built with the flag off")
    monkeypatch.setattr(mod._voice_warm, "VoiceWarmTurn", boom)
    said = _say(mod, [GREET, user("how is the weather")])
    assert said == "The weather is fine today."
    assert len(cold) == 1 and sp.procs == []


def test_flag_off_output_is_the_same_bytes_as_before(monkeypatch, tmp_path):
    """Pinned against the cold path's own output: the same request, flag unset vs =0, with a time-free view
    of the SSE (the chunks carry `created`)."""
    outs = []
    for flag in (None, "0"):
        mod, _sp, _pool, cold, _ = _load(monkeypatch, tmp_path, flag=flag,
                                         cold_replies=[envelope(("knowledge", {"query": "kai"})), "Kai designs."])
        raw = _post(mod, [GREET, user("who is kai")]).get_data(as_text=True)
        outs.append(([json.loads(x[6:]).get("choices") for x in raw.splitlines()
                      if x.startswith("data: ") and "[DONE]" not in x],
                     [re.sub(r"call_[0-9a-f]{12}", "call_ID", c.stdin) for c in cold]))
    assert outs[0] == outs[1]


# --- prose turn on the warm process --------------------------------------------------------

def test_a_prose_turn_is_answered_by_the_warm_process_and_the_next_turn_reuses_it(monkeypatch, tmp_path):
    mod, sp, pool, cold, _ = _load(monkeypatch, tmp_path,
                                   script=["It is sunny out. Enjoy the day.", "Rain tomorrow. Bring a coat."])
    h1 = [GREET, user("how is the weather")]
    s1 = _say(mod, h1)
    assert s1 == "It is sunny out. Enjoy the day." and cold == []
    s2 = _say(mod, h1 + [asst(s1), user("and tomorrow")])
    assert s2 == "Rain tomorrow. Bring a coat." and cold == []
    assert len(sp.procs) == 1
    second = sp.procs[0].written[1]
    assert second.endswith("and tomorrow") and "how is the weather" not in second
    argv = sp.procs[0].argv
    system = argv[argv.index("--system-prompt") + 1]
    assert "--- TIME:" not in system, "the live blocks are per turn, not frozen in the system prompt"
    assert "--- TIME:" in second


def test_a_single_sentence_reply_is_spoken_by_the_cold_branch_from_the_warm_text(monkeypatch, tmp_path):
    mod, sp, pool, cold, _ = _load(monkeypatch, tmp_path, script=["Yes, it is live."])
    assert _say(mod, [GREET, user("is it live")]) == "Yes, it is live."
    assert cold == [] and len(sp.procs) == 1


# --- tools ---------------------------------------------------------------------------------

def test_a_tool_envelope_runs_the_tools_and_the_result_goes_back_to_the_same_process(monkeypatch, tmp_path):
    mod, sp, pool, cold, ran = _load(monkeypatch, tmp_path, tool_result="kai: product designer",
                                     script=[envelope(("knowledge", {"query": "kai"})), "Kai is the product designer."])
    said = _say(mod, [GREET, user("who is kai")])
    assert said.strip() == "Kai is the product designer."
    assert ran == [("knowledge", {"query": "kai"})] and cold == []
    assert len(sp.procs) == 1 and sp.procs[0].written[1].startswith("TOOL RESULT (knowledge): kai: product designer")


def test_a_cold_fallback_after_a_tool_round_keeps_the_turns_ledger(monkeypatch, tmp_path):
    note = ("remember_note", {"note": "prefers mornings"})
    mod, sp, pool, cold, ran = _load(monkeypatch, tmp_path, tool_result="saved",
                                     script=[envelope(note), {"text": "x", "die_after": 0}],
                                     cold_replies=[envelope(note), "Saved it."])
    said = _say(mod, [GREET, user("remember I prefer mornings")])
    assert [r for r in ran if r[0] == "remember_note"] == [note], "a cold fallback must not run a send twice"
    assert said.strip() == "Saved it." and len(cold) == 2


# --- failures ------------------------------------------------------------------------------

def test_the_watchdog_gives_one_cold_reply(monkeypatch, tmp_path):
    mod, sp, pool, cold, _ = _load(monkeypatch, tmp_path, script=[{"hang": True}], cold_replies=["Cold reply here."])
    t0 = time.time()
    said = _say(mod, [GREET, user("hello there")])
    assert said == "Cold reply here." and len(cold) == 1
    assert sp.procs[0].killed and time.time() - t0 < 10


def test_no_snag_line_after_speech_when_a_tool_raises(monkeypatch, tmp_path):
    mod, sp, pool, cold, _ = _load(monkeypatch, tmp_path, tool_result=RuntimeError("tool blew up"),
                                   script=["Checking on that now. One moment please. " + envelope(("knowledge", {}))])
    said = _say(mod, [GREET, user("who is kai")])
    assert said.startswith("Checking on that now.")
    assert "snag" not in said and cold == []


def test_no_fallback_at_the_round_limit_after_speech(monkeypatch, tmp_path):
    loop = [envelope(("knowledge", {"query": f"q{i}"})) for i in range(8)]
    mod, sp, pool, cold, ran = _load(monkeypatch, tmp_path,
                                     script=["Let me look into it. This may take a bit. " + loop[0]] + loop[1:])
    said = _say(mod, [GREET, user("dig into the outage")])
    assert said.startswith("Let me look into it.") and cold == [], "no forced cold final after speech"


# --- divergence ----------------------------------------------------------------------------

def test_f2_suppression_does_not_discard(monkeypatch, tmp_path):
    mod, sp, pool, cold, _ = _load(monkeypatch, tmp_path, script=["First answer here. And more."])
    monkeypatch.setattr(mod, "_REQ_GUARD", mod._voice_guards.RecentRequestGuard(ttl=15.0))
    h = [GREET, user("what is up")]
    s1 = _say(mod, h)
    assert s1 == "First answer here. And more."
    assert _say(mod, h) == "", "the identical re-send is suppressed"
    assert pool.live_count() == 1 and not sp.procs[0].killed


def test_a_canned_silence_line_in_history_respawns_seeded(monkeypatch, tmp_path):
    mod, sp, pool, cold, _ = _load(monkeypatch, tmp_path, script=["Answer one. Fine.", "Answer two. Fine."])
    h = [GREET, user("first question")]
    s1 = _say(mod, h)
    # the vendor's history has a standby line this process never wrote
    _say(mod, h + [asst(s1), user("second question")] + [])
    assert len(sp.procs) == 1
    h3 = h + [asst(s1), user("second question"), asst("Take your time, I'm right here."), user("third")]
    _say(mod, h3)
    assert len(sp.procs) == 2 and sp.procs[0].killed


# --- VQ-6 ----------------------------------------------------------------------------------

def test_a_superseded_partial_is_killed_and_never_falls_back(monkeypatch, tmp_path):
    gate = threading.Event()
    mod, sp, pool, cold, _ = _load(monkeypatch, tmp_path, script=[
        {"text": "Partial answer starts. It keeps going for a while here.", "pause_after": 6, "gate": gate},
        "Full answer now. Here it is."])
    r1 = _post(mod, [GREET, user("what is the")], buffered=False)
    it = iter(r1.response)
    first = next(it)
    assert b"Partial answer starts." in first
    box = {}
    th = threading.Thread(target=lambda: box.update(full=_say(mod, [GREET, user("what is the status of the deploy")])),
                          daemon=True)
    th.start()
    th.join(10)
    assert box.get("full") == "Full answer now. Here it is.", "the full utterance waited on the partial's process"
    gate.set()
    rest = b"".join(it)
    assert b"[DONE]" in rest and b"keeps going" not in rest
    assert sp.procs[0].killed and cold == [], "a cancelled partial never falls back cold"


# --- call end ------------------------------------------------------------------------------

def test_finalize_call_discards_the_calls_process(monkeypatch, tmp_path):
    mod, sp, pool, cold, _ = _load(monkeypatch, tmp_path, script=["Sure thing here. Done now."])
    _say(mod, [GREET, user("hi")])
    assert pool.live_count() == 1
    monkeypatch.setattr(mod, "finalize_from_client", lambda **kw: None)
    r = mod.app.test_client().post("/finalize-call", json={"conv_id": "conv_el_1"},
                                   environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert r.status_code in (200, 202)
    assert pool.live_count() == 0 and sp.procs[0].killed


def test_relay_close_discards_the_calls_process(monkeypatch, tmp_path):
    mod, sp, pool, cold, _ = _load(monkeypatch, tmp_path, script=["Sure thing here. Done now."], relay=True)
    _say(mod, [GREET, user("hi")])
    assert pool.live_count() == 1
    mod._relay_finalize("conv_el_1")
    assert pool.live_count() == 0 and sp.procs[0].killed


# --- scope and resources -------------------------------------------------------------------

def test_hume_and_non_claude_turns_stay_cold(monkeypatch, tmp_path):
    mod, sp, pool, cold, _ = _load(monkeypatch, tmp_path, cold_replies=["Cold one.", "Cold two."])
    r = mod.app.test_client().post("/v1/chat/completions?custom_session_id=HUME1",
                                   json={"messages": [GREET, user("hello")]},
                                   headers={"Authorization": f"Bearer {mod.BEARER_TOKEN}"},
                                   environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert "".join(_deltas(r.get_data(as_text=True))) == "Cold one."
    monkeypatch.setattr(mod, "brain", RuntimeBrain("codex", "codex-fake", runner=lambda c, t: (cold.append(c), "Cold two.")[1]))
    assert _say(mod, [GREET, user("hello again")]) == "Cold two."
    assert sp.procs == []


def test_the_voice_process_is_niced_and_runs_without_the_parent_session_env(monkeypatch, tmp_path):
    mod, sp, pool, cold, _ = _load(monkeypatch, tmp_path, script=["Fine. Thanks."])
    seen = {}
    monkeypatch.setattr(mod.subprocess, "Popen", lambda argv, **kw: seen.update(argv=argv, env=kw.get("env")) or object())
    mod._spawn_voice_warm(["claude", "-p"], env={"A": "1"})
    assert seen["argv"][:3] == ["nice", "-n", "5"] and seen["argv"][3:] == ["claude", "-p"]
    monkeypatch.setenv("CLAUDECODE", "1")
    _say(mod, [GREET, user("hello")])
    assert "CLAUDECODE" not in (sp.procs[0].env or {})


def test_memory_under_two_gb_refuses(monkeypatch, tmp_path):
    mod, *_ = _load(monkeypatch, tmp_path)
    import builtins
    real_open = builtins.open

    def fake_open(path, *a, **k):
        if path == "/proc/meminfo":
            import io
            return io.StringIO("MemTotal: 33554432 kB\nMemAvailable: 1048576 kB\n")
        return real_open(path, *a, **k)
    monkeypatch.setattr(builtins, "open", fake_open)
    assert mod._voice_warm_mem_refusal() == "mem_low"


def test_the_gm_status_redirect_never_speaks_a_cold_reply_after_warm_speech(monkeypatch, tmp_path):
    mod, sp, pool, cold, ran = _load(monkeypatch, tmp_path, cold_replies=["Cold redirect answer."], script=[
        "Checking the project now. One moment please. " + envelope(("gm_command", {"prompt": "project status"}))])
    said = _say(mod, [GREET, user("what is the project status")])
    assert said.startswith("Checking the project now.")
    assert "Cold redirect answer" not in said and cold == [], "a cold reply after warm speech is a second reply"
