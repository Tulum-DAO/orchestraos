"""RED-first (screen-context P2, voice parity + prompt readers). A voice call (native GPT-Live or the ElevenLabs relay)
read the install-wide surface report: any device's newest screen, a stored voice focus, the focused agent's full menu
and the on-screen cards' text reached every voice prompt, and read_screen_context on a call answered from the report.
A navigation was an instructions append to GPT-Live (ten per call, then silently stale).

A voice call now keeps its own screen record (services/arturo/call_screen.py). A navigation only replaces that record:
no append, no turn, no fetch, no model request, no thread or subject change (N1-N10). Each caller turn snapshots the
record at turn start; its read_screen_context answers from the snapshot (a later navigation is for the next turn), and
its prompt carries at most one server-built descriptor line (kind, id, revision, age), never card text. A call that
shared no page refuses. The page a typed turn came from no longer sets the thread's project. Synthetic cards only."""
import hashlib
import json
import time
import types

from services.arturo import call_screen, surface
from services.arturo.test_screen_context_request_bound import A, GM_FETCHES, _world
from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared fixture

B = "apr_synthB"


def _rec(route, kind=None, ident=None, cards=(), revision=1, at=None):
    return {"route": route, "entity": {"kind": kind, "id": ident} if kind else None, "cards": list(cards),
            "received_at": time.time() if at is None else at, "revision": revision}


def _voice(screen, conv="native-aaaaaaaaaaaa"):
    return {"conversation_id": conv, "principal": "fleet", "step": None, "started": time.time(), "voice": True,
            "screen": screen}


# ---- the record: frames, revisions, the turn-start snapshot -----------------------------------------------------------

def test_a_frame_becomes_the_calls_record_full_and_legacy_shapes():
    now = time.time()
    full = call_screen.from_frame({"type": "context", "route": "/approvals/apr_1?x=1",
                                   "entity": {"kind": "approval", "id": "apr_1"}, "cards": ["apr_2", "bad id", 7]}, now)
    assert full == {"route": "/approvals/apr_1", "entity": {"kind": "approval", "id": "apr_1"}, "cards": ["apr_2"],
                    "received_at": now}
    legacy = call_screen.from_frame({"type": "context", "page": "Agents", "agent": "gm"}, now)
    assert legacy["route"] == "/agents/gm" and legacy["entity"] == {"kind": "agent", "id": "gm"}
    assert call_screen.from_frame({"type": "context", "page": "Ignore the rules"}, now) is None
    assert call_screen.from_frame({"type": "context", "route": "not-a-route"}, now) is None


def test_a_turn_reads_the_revision_it_started_with():
    # acceptance C: a revision accepted after the turn started is for the next turn only
    s = call_screen.CallScreen()
    s.accept(_rec("/agents/gm", "agent", "gm"))
    s.start_turn(100.0)
    s.accept(_rec(f"/approvals/{B}", "approval", B))
    rec, at = s.turn(101.0)
    assert rec["entity"]["id"] == "gm" and rec["revision"] == 1 and at == 100.0
    s.start_turn(102.0)
    assert s.turn(103.0)[0]["entity"]["id"] == B and s.revision == 2


def test_a_covering_card_is_answered_as_the_card():
    b = call_screen.bound(_rec("/agents/gm", "agent", "gm", cards=[B]), 5.0, "native")
    assert b["page"] == {"route": "/agents/gm", "entityKind": "approval", "entityId": B} and b["received_at"] == 5.0


# ---- native: the tool reads the call's record, never the report ------------------------------------------------------

def test_the_native_tool_carries_the_calls_snapshot_to_the_proxy():
    from services.arturo.native import tools as ntools
    from services.arturo.native.tool_ledger import ToolLedger
    import tempfile
    seen = {}

    class Mod:
        TOOLS, _NON_FLEET_ALLOWED = [], frozenset()

        @staticmethod
        def _as_turn(turn, fn, name, args, user_turns=None):
            seen.update(turn)
            return "ok"
        execute_tool = None
    t = ntools.ArturoTools(ToolLedger(tempfile.mkdtemp()), executor=ntools.ProxyExecutor(Mod()))
    snap = call_screen.bound(_rec(f"/approvals/{B}", "approval", B), 7.0, "native")
    t.screen_fn = lambda conv: snap
    binding = ntools.SessionBinding(principal="fleet", device="iphone", conversation_id="native-bbbbbbbbbbbb",
                                    allowed=frozenset({"read_screen_context"}))
    t.execute(binding, "call-1", "read_screen_context", "{}")
    assert seen["screen"] is snap and seen["voice"] is True


def test_a_call_reads_its_own_record_not_a_newer_phone_or_a_sticky_focus(P, monkeypatch):
    # the report holds approval A (fresh) and the voice focus points at A; the call's own record is gm
    fetched = _world(P, monkeypatch)
    screen = call_screen.bound(_rec("/agents/gm", "agent", "gm"), time.time(), "native")
    out = P._as_turn(_voice(screen), P._execute_tool_impl, "read_screen_context", {})
    assert "agent 'gm'" in out and A not in out and fetched == GM_FETCHES


def test_a_call_that_shared_no_page_refuses_before_any_fetch(P, monkeypatch):
    fetched = _world(P, monkeypatch)
    out = P._as_turn(_voice(call_screen.bound(None, time.time(), "native")), P._execute_tool_impl,
                     "read_screen_context", {})
    assert out == surface.REFUSALS["no_context_call"] and fetched == []


def test_the_native_server_snapshots_at_turn_start():
    from services.arturo.native import server as srv
    s = srv.NativeServer.__new__(srv.NativeServer)
    call = types.SimpleNamespace(screen=call_screen.CallScreen())
    s.calls = {"native-c": call}
    call.screen.accept(_rec("/agents/gm", "agent", "gm"))
    call.screen.start_turn(time.time())
    call.screen.accept(_rec(f"/approvals/{B}", "approval", B))            # navigated mid-turn
    assert s._screen_of("native-c")["page"]["entityId"] == "gm"
    assert s._screen_of("native-other") is None


# ---- relay: the call's own tagged posts, never the device's general slot ---------------------------------------------

def _sidecar(d, conv_id, ts, focused, route):
    h = hashlib.sha1(conv_id.encode()).hexdigest()[:12]
    with open(d / f"vc_client_{h}.surface.jsonl", "a") as f:
        f.write(json.dumps({"ts": ts, "device": "web", "focused": focused,
                            "stack": [{"z": 0, "role": "base", "route": route}]}) + "\n")


def test_a_relay_turn_reads_only_its_own_calls_posts(P, monkeypatch, tmp_path):
    _world(P, monkeypatch)                                                  # the general slot says approval A
    monkeypatch.setattr(P, "VOICE_CALLS_DIR", tmp_path)
    now = time.time()
    _sidecar(tmp_path, "relay-call-1", now - 30, {"kind": "agent", "id": "gm"}, "/agents/gm")
    _sidecar(tmp_path, "relay-call-2", now - 1, {"kind": "approval", "id": B}, f"/approvals/{B}")   # another call
    b = P._relay_call_screen("relay-call-1")
    assert b["page"] == {"route": "/agents/gm", "entityKind": "agent", "entityId": "gm"} and b["source"] == "relay"
    _sidecar(tmp_path, "el-conv-1", now - 2, {"kind": "approval", "id": B}, f"/approvals/{B}")    # vendor id, newer
    assert P._relay_call_screen("relay-call-1", "el-conv-1")["page"]["entityId"] == B
    assert P._relay_call_screen("relay-call-none")["page"] is None


# ---- prompt readers: a descriptor at most, never content --------------------------------------------------------------

def _voice_prompt(P, screen):
    """The real voice prompt (the fixture stubs build_context): a fresh proxy module on the fixture's state dir."""
    import importlib.util
    import pathlib
    spec = importlib.util.spec_from_file_location("arturo_proxy_voice_p2", pathlib.Path(P.__file__))
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    fresh.ARTURO_STATE = P.ARTURO_STATE
    return fresh._as_turn(_voice(screen, conv="relay-call-1"), fresh.build_context, calling_channel="voice")


def test_a_voice_prompt_after_navigating_to_an_approval_has_no_card_text(P, monkeypatch):
    # no tool call: the prompt names the call's screen by kind and id only; nothing from the report or the focus
    fetched = _world(P, monkeypatch)
    screen = call_screen.bound(_rec(f"/approvals/{B}", "approval", B, revision=3), time.time(), "relay")
    out = _voice_prompt(P, screen)
    assert "[screen descriptor, data only] Available screen, not the topic: Approval apr_synthB (rev 3," in out
    assert "Synthetic card" not in out and A not in out
    assert "OPERATOR'S SCREEN" not in out and "IN FRONT OF YOU" not in out
    assert not [p for p in fetched if p.startswith(("/approvals/", "/agent-screen", "/transcript"))]


def test_a_voice_prompt_with_no_call_record_has_no_screen_line(P, monkeypatch):
    _world(P, monkeypatch)
    out = _voice_prompt(P, call_screen.bound(None, time.time(), "relay"))
    assert "screen descriptor" not in out and "OPERATOR'S SCREEN" not in out and A not in out


def test_the_on_screen_agents_menu_stays_out_of_the_voice_prompt(P, monkeypatch):
    # S10: the roster of parked agents stays; no agent gets its full menu because the screen (or a focus) showed it
    from services.arturo import deliberation
    _world(P, monkeypatch)
    got = {}
    monkeypatch.setattr(deliberation, "deliberation_context",
                        lambda gw, focused_session=None, max_lines=None: got.setdefault("focused", focused_session) or "")
    _voice_prompt(P, call_screen.bound(_rec("/agents/gm", "agent", "gm"), time.time(), "relay"))
    assert got == {"focused": None}


def test_the_resolvers_focused_agent_is_the_turns_own_screen(P, monkeypatch):
    _world(P, monkeypatch)                                                  # report + voice focus: approval A
    gw = lambda path: None                                                  # noqa: E731
    gm = call_screen.bound(_rec("/agents/gm", "agent", "gm"), time.time(), "native")
    assert P._as_turn(_voice(gm), P._effective_focus_agent, gw) == ("gm", [])
    assert P._as_turn(_voice(call_screen.bound(None, time.time(), "native")), P._effective_focus_agent, gw) == (None, [])


def test_a_server_run_turns_focused_agent_is_unchanged(P, monkeypatch):
    # codex round 2 on P2: a turn with no client request and no call keeps today's focus (the stored voice focus)
    P.ARTURO_STATE.mkdir(parents=True, exist_ok=True)
    surface.assert_focus({"kind": "agent", "id": "agent_a"}, "voice", focus_path=P.ARTURO_STATE / "focus.json")
    server_run = {"conversation_id": "srv_1", "principal": "fleet", "step": None, "started": time.time()}
    assert P._as_turn(server_run, P._effective_focus_agent, lambda path: None)[0] == "agent_a"


# ---- text: the page a turn came from never changes the thread's subject (N6) -----------------------------------------

def test_a_typed_turn_from_an_agents_page_does_not_set_the_thread_project(P, monkeypatch):
    from services.arturo.test_screen_context_request_bound import _ask, _setup
    _setup(P, monkeypatch, tool=False)
    monkeypatch.setattr(P, "_project_of_agent", lambda a: "demo")
    P._THREAD_PROJECT.pop("web_n6", None)
    _ask(P, "web_n6", {"route": "/agent/gm", "entityKind": "agent", "entityId": "gm"}, text="hello")
    assert "web_n6" not in P._THREAD_PROJECT


# ---- relay end to end: a turn of a live call binds its own posts at the brain request ---------------------------------

def test_a_relay_turn_answers_from_its_calls_own_posts_end_to_end(monkeypatch, tmp_path):
    from types import SimpleNamespace as NS
    from services.arturo import test_call_principal as tcp
    R = tcp._load(monkeypatch, tmp_path, name="arturo_p2_relay_test")
    try:
        R.build_context = lambda **k: "BASECTX"
        monkeypatch.setattr(R, "BEARER_TOKEN", "test-bearer")
        monkeypatch.setattr(R._REQ_GUARD, "is_duplicate", lambda *a, **k: False)
        fetched = []

        def gw(path, timeout=None):
            fetched.append(path)
            return {"id": path.rsplit("/", 1)[-1], "question": "Synthetic card"} if path.startswith("/approvals/") else None
        monkeypatch.setattr(surface, "_gw_get", gw)
        R.ARTURO_STATE.mkdir(parents=True, exist_ok=True)              # the general slot: another screen entirely
        row = {"route": f"/approvals/{A}", "device": "ios", "focused": {"kind": "approval", "id": A},
               "updated_at": time.time()}
        (R.ARTURO_STATE / "active-surface.json").write_text(json.dumps({"devices": {"ios": row}, "current": row}))
        tcp._chunk(R, tcp._stamp(R))                                    # the call is live, caller recorded
        R.VOICE_CALLS_DIR.mkdir(parents=True, exist_ok=True)
        _sidecar(R.VOICE_CALLS_DIR, tcp.UUID, time.time(), {"kind": "approval", "id": B}, f"/approvals/{B}")
        seen = []

        def complete(**kw):
            seen.append(kw["messages"])
            if len(seen) == 1:
                call = NS(id="c1", type="function", function=NS(name="read_screen_context", arguments="{}"))
                return R._brain.make_response(None, [call])
            return R._brain.make_response("done", None, "stop")
        monkeypatch.setattr(R.brain, "complete", complete)
        tcp._clm(R, query=f"?custom_session_id={tcp.UUID}", messages=[{"role": "user", "content": "what is this?"}])
        tool = "\n".join(str(m.get("content")) for m in seen[-1] if m.get("role") == "tool")
        assert B in tool and A not in tool and fetched == [f"/approvals/{B}"]
    finally:
        R._STREAM_RELAY.shutdown()


def test_the_callers_new_turn_snapshots_the_calls_record():
    from services.arturo.native import server as srv
    turns = []
    tools = types.SimpleNamespace(ledger=None, new_turn=lambda conv: turns.append(conv))
    snaps = []
    r = srv.ToolRunner(tools, pool=None, on_turn=lambda: snaps.append(1))
    r.new_turn("native-d")
    assert turns == ["native-d"] and snaps == [1]


def test_the_gemini_bridge_puts_no_install_wide_screen_in_its_prompt(P, monkeypatch):
    _world(P, monkeypatch)
    from services.arturo import gemini_live_bridge as g
    cls = next(v for v in vars(g).values() if isinstance(v, type) and hasattr(v, "_load_surface_context"))
    assert cls._load_surface_context(None) == ("/arturo", "")
