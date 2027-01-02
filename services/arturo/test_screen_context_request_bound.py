"""RED-first (screen-context commission, 2027-01-02). A phone had shown an approval card; in the browser the operator
opened an agent's chat (chip "Agent · gm"), asked Arturo "what am I looking at", got that approval, started a brand-new
Arturo thread and got it again. read_screen_context on a typed turn read the install-wide surface report (the phone's
row), not the page the request carried.

A typed turn (/text, /text/stream) now answers from the page its own request carried, validated and held by the server
for the turn. Another device's row, however fresh, the stored voice focus, an active call's screen and old thread
history never reach it. A missing (or dismissed) or expired page refuses honestly BEFORE any gateway fetch. Thread
identity/history and screen context stay separate. Synthetic cards only.

Repros from the commission: A (browser on gm, newer phone approval), B (stale install-wide approval), C (sticky voice
focus on an approval vs the page's gm) are red on main; D (the gm page fetches exactly gm) stays green."""
import json
import time
import types

from services.arturo import surface
from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared fixture

A = "apr_synthA"
GM = {"route": "/agent/gm", "entityKind": "agent", "entityId": "gm"}
GM_LIST = {"route": "/agents", "entityKind": "agent", "entityId": "gm"}
APPROVAL_B = {"route": "/approvals/apr_synthB", "entityKind": "approvals", "entityId": "apr_synthB"}
GM_FETCHES = ["/agent-screen?session=gm&lines=60", "/agents", "/transcript?agent=gm&limit=40"]


def _world(P, monkeypatch, age_s=1.0):
    """The phone's row holds approval A (fresh unless age_s says otherwise), a call's screen sidecar names it, and a
    sticky voice focus points at it: everything a typed turn must NOT read."""
    P.ARTURO_STATE.mkdir(parents=True, exist_ok=True)
    now = time.time()
    row = {"route": f"/approvals/{A}", "device": "ios", "focused": {"kind": "approval", "id": A},
           "stack": [{"z": 0, "role": "base", "route": f"/approvals/{A}"}, {"z": 1, "role": "overlay", "kind": "call"}],
           "updated_at": now - age_s}
    (P.ARTURO_STATE / "active-surface.json").write_text(json.dumps({"devices": {"ios": row}, "current": row}))
    surface.assert_focus({"kind": "approval", "id": A}, "voice", now=now - 86400, focus_path=P.ARTURO_STATE / "focus.json")
    fetched = []

    def gw(path, timeout=None):
        fetched.append(path)
        if path.startswith("/approvals/"):
            return {"id": path.rsplit("/", 1)[-1], "question": "Synthetic card"}
        if path.startswith("/agent-screen"):
            return {"pane": "synthetic pane"}
        if path == "/agents":
            return {"agents": [{"session": "gm", "state": "idle", "activity": "waiting"}]}
        if path.startswith("/transcript"):
            return {"turns": []}
        return None
    monkeypatch.setattr(surface, "_gw_get", gw)
    return fetched


def _brain(P, tool=True, pause_s=0.0):
    """A brain that reads the screen once (tool=True) then answers; every prompt it was sent is kept."""
    seen = []
    call = types.SimpleNamespace(id="tc1", type="function",
                                 function=types.SimpleNamespace(name="read_screen_context", arguments="{}"))

    def complete(model=None, messages=None, **kw):
        seen.append(messages)
        if tool and not any(m.get("role") == "tool" for m in messages):
            time.sleep(pause_s)
            return P._brain.make_response("", [call], "tool_calls")
        return P._brain.make_response("Here is what I see.", None, "stop")
    P.brain = types.SimpleNamespace(kind="test", model="default", complete=complete,
                                    describe=lambda: {"kind": "test", "model": "default"})
    return seen


def _ask(P, conv, page, text="What am I looking at?"):
    seen = P._test_seen
    n = len(seen)
    code, _ = P.text_turn(text, conv, principal="fleet", context=page, turn_id=f"turn-{conv}-{n}",
                          received_at=time.time())                # what the /text endpoint passes
    assert code == 200
    msgs = seen[-1] if len(seen) > n else []
    tool = "\n".join(str(m.get("content") or "") for m in msgs if m.get("role") == "tool")
    prompt = "\n".join(str(m.get("content") or "") for m in msgs if m.get("role") != "tool")
    return tool, prompt


def _setup(P, monkeypatch, tool=True, pause_s=0.0, age_s=1.0):
    fetched = _world(P, monkeypatch, age_s=age_s)
    P._test_seen = _brain(P, tool=tool, pause_s=pause_s)
    return fetched


# ---- the named acceptance cases -----------------------------------------------------------------------------------

def test_new_thread_on_gm_grounds_on_gm_first_ask(P, monkeypatch, caplog):
    import logging
    caplog.set_level(logging.INFO)
    fetched = _setup(P, monkeypatch)
    _ask(P, "web_old", APPROVAL_B)                         # an older thread that did look at an approval
    for conv, page in (("web_new1", GM), ("web_new2", GM_LIST)):    # route /agent/gm, or unchanged /agents + entity
        del fetched[:]
        tool, prompt = _ask(P, conv, page)
        assert "agent 'gm'" in tool and A not in tool and "apr_synthB" not in tool, tool
        assert fetched == GM_FETCHES
        assert A not in prompt and "apr_synthB" not in prompt
        assert len(P._THREADS.get_thread(conv)["turns"]) == 2  # a fresh thread: this exchange only
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("SCREEN-CONTEXT")]
    assert lines and all("source=request_context entity=" not in x or "entity=agent:" in x for x in lines)
    assert sum("source=request_context" in x and "entity=agent:" in x for x in lines) == 2
    assert not any("gm" in x.split("entity=")[1] for x in lines)          # ids are hashed in the log
    # the no-tool case: the prompt alone never carries another client's row
    P._test_seen = _brain(P, tool=False)
    tool, prompt = _ask(P, "web_new3", GM)
    assert tool == "" and A not in prompt and "entity=agent:gm" in prompt


def test_same_thread_navigation_updates_context_without_reset(P, monkeypatch):
    _setup(P, monkeypatch)
    t1, _ = _ask(P, "web_nav", GM)
    t2, _ = _ask(P, "web_nav", APPROVAL_B)
    t3, _ = _ask(P, "web_nav", GM)
    assert "agent 'gm'" in t1 and "approval apr_synthB" in t2 and "agent 'gm'" in t3
    assert A not in t1 + t2 + t3
    turns = P._THREADS.get_thread("web_nav")["turns"]
    assert len(turns) == 6 and [t["role"] for t in turns] == ["user", "assistant"] * 3    # one thread, history kept


def test_two_threads_on_two_clients_stay_isolated(P, monkeypatch):
    _setup(P, monkeypatch)
    x1, _ = _ask(P, "web_tab_x", GM)
    y1, _ = _ask(P, "web_tab_y", APPROVAL_B)
    x2, _ = _ask(P, "web_tab_x", GM)                        # after the other tab's read: still its own page
    assert "agent 'gm'" in x1 and "agent 'gm'" in x2 and "approval apr_synthB" in y1
    assert "apr_synthB" not in x1 + x2 and "agent 'gm'" not in y1 and A not in x1 + x2 + y1


def test_an_active_calls_screen_row_never_reaches_a_text_turn(P, monkeypatch):
    _setup(P, monkeypatch, age_s=0.1)                       # the call's phone row, a tenth of a second old
    tool, prompt = _ask(P, "web_during_call", GM)
    assert "agent 'gm'" in tool and A not in tool and A not in prompt


# ---- the commission's repros -------------------------------------------------------------------------------------

def test_repro_A_the_browser_page_beats_a_newer_phone_approval(P, monkeypatch):
    fetched = _setup(P, monkeypatch, age_s=0.5)
    tool, _ = _ask(P, "web_a", GM)
    assert f"/approvals/{A}" not in fetched and "agent 'gm'" in tool


def test_repro_B_a_stale_install_wide_approval_is_never_fetched(P, monkeypatch):
    fetched = _setup(P, monkeypatch, age_s=600)
    tool, _ = _ask(P, "web_b", None)                        # no page with the message
    assert fetched == [] and tool == surface.REFUSALS["no_context"]


def test_repro_C_a_sticky_voice_focus_never_beats_the_page(P, monkeypatch):
    fetched = _setup(P, monkeypatch)
    (P.ARTURO_STATE / "active-surface.json").write_text(json.dumps({"devices": {}, "current": {
        "route": "/agents", "device": "web", "focused": {"kind": "agent", "id": "gm"}, "updated_at": time.time()}}))
    tool, _ = _ask(P, "web_c", GM_LIST)
    assert f"/approvals/{A}" not in fetched and "agent 'gm'" in tool


def test_repro_D_the_gm_page_fetches_exactly_gm(P, monkeypatch):
    fetched = _setup(P, monkeypatch)
    (P.ARTURO_STATE / "focus.json").unlink()
    (P.ARTURO_STATE / "active-surface.json").write_text(json.dumps({"devices": {}, "current": {
        "route": "/agents", "device": "web", "focused": {"kind": "agent", "id": "gm"}, "updated_at": time.time()}}))
    tool, _ = _ask(P, "web_d", GM_LIST)
    assert fetched == GM_FETCHES and "agent 'gm'" in tool


# ---- refusals and route forms ------------------------------------------------------------------------------------

def test_agent_and_agents_routes_are_the_same_agent():
    assert surface.request_entity({"route": "/agent/gm"}) == surface.request_entity({"route": "/agents/gm"}) \
        == ("agent", "gm")


def test_the_voice_resolver_keeps_its_route_rules(tmp_path):
    # the /agent alias is a typed turn's page only: the surface report's /agent/<id> route still falls through to
    # its focused entity, as on main (voice gets the alias deliberately, with its own change)
    p = tmp_path / "active-surface.json"
    p.write_text(json.dumps({"devices": {}, "current": {"route": "/agent/gm", "updated_at": time.time(),
                                                        "focused": {"kind": "approval", "id": A}}}))
    fetched = []

    def gw(path, timeout=None):
        fetched.append(path)
        return {"id": A} if path == f"/approvals/{A}" else None
    assert surface.route_kind("/agent/gm") == (None, None)
    out = surface.resolve_screen(p, gw_get=gw, focus_path=tmp_path / "focus.json")
    assert fetched == [f"/approvals/{A}"] and f"approval {A}" in out


def test_a_missing_or_dismissed_page_refuses_before_any_fetch(P, monkeypatch):
    fetched = _setup(P, monkeypatch)
    tool, _ = _ask(P, "web_none", None)
    assert fetched == [] and tool == surface.REFUSALS["no_context"]


def test_an_expired_page_refuses_before_any_fetch(P, monkeypatch):
    monkeypatch.setattr(surface, "REQUEST_TTL_S", 0.0, raising=False)
    fetched = _setup(P, monkeypatch, pause_s=0.05)          # the tool runs after the page's time is up
    tool, _ = _ask(P, "web_old_page", GM)
    assert fetched == [] and tool == surface.REFUSALS["expired"]


def test_a_page_that_names_nothing_refuses_before_any_fetch(P, monkeypatch):
    fetched = _setup(P, monkeypatch)
    tool, _ = _ask(P, "web_list", {"route": "/approvals"})
    assert fetched == [] and "names nothing" in tool and A not in tool


def test_the_pages_entity_is_the_top_layer_over_its_route(P, monkeypatch):
    _setup(P, monkeypatch)
    tool, _ = _ask(P, "web_overlay", {"route": "/approvals/apr_synthB", "entityKind": "agent", "entityId": "gm"})
    assert "agent 'gm'" in tool and "apr_synthB" not in tool


def test_a_voice_turn_with_no_call_record_never_reads_the_surface_report(P, monkeypatch):
    # screen-context P2 (voice parity): a voice turn reads its call's own record; with none it refuses, fetching nothing
    fetched = _setup(P, monkeypatch)
    voice_turn = {"conversation_id": "call_v1", "principal": "fleet", "step": None, "started": time.time(),
                  "voice": True}
    out = P._as_turn(voice_turn, P._execute_tool_impl, "read_screen_context", {})
    assert out == surface.REFUSALS["no_context_call"] and fetched == []


def test_a_text_prompt_never_carries_another_clients_screen(P, monkeypatch):
    # no tool call at all: what the brain is sent for a typed turn on gm names gm's page, never the phone's approval
    _setup(P, monkeypatch, tool=False)
    tool, prompt = _ask(P, "web_prompt_only", GM)
    assert tool == "" and A not in prompt and "entity=agent:gm" in prompt


def test_a_streamed_turn_reads_the_page_it_came_from_and_keeps_it_on_fallback(P, monkeypatch):
    fetched = _setup(P, monkeypatch)
    monkeypatch.setattr(P, "_stamped_principal", lambda req: "fleet")
    got = {}

    def fake_stream_turn(**kw):
        got["tool"] = kw["run_tools"]([{"name": "read_screen_context", "arguments": {}}])[0]["result"]
        got["fallback"] = kw["fallback"]()                  # the whole-reply path continues THIS turn
        yield {"event": "turn.end", "data": {"turn_id": "t", "conversation_id": "web_s1", "reply_text": "ok",
                                             "tools_called": [], "brain": {}}}
    monkeypatch.setattr(P._text_stream, "stream_turn", fake_stream_turn)
    with P.app.test_client() as c:
        c.post("/text/stream", json={"text": "what is this", "conversation_id": "web_s1", "context": GM}).get_data()
    assert "agent 'gm'" in got["tool"] and A not in got["tool"]
    fb_tool = "\n".join(str(m.get("content") or "") for m in P._test_seen[-1] if m.get("role") == "tool")
    assert "agent 'gm'" in fb_tool and A not in fb_tool
    assert f"/approvals/{A}" not in fetched


def test_the_text_endpoint_counts_the_pages_age_from_before_the_lock_wait(P, monkeypatch):
    seen = {}

    def fake_text_turn(*a, **kw):
        seen["received_at"], seen["called_at"] = kw.get("received_at"), time.time()
        return 200, {"ok": True, "reply_text": "ok"}
    monkeypatch.setattr(P, "text_turn", fake_text_turn)
    real_acquire = P._TURN_LOCKS.acquire

    def slow_acquire(cid):
        time.sleep(0.2)                                     # another turn on this conversation holds the lock
        return real_acquire(cid)
    monkeypatch.setattr(P._TURN_LOCKS, "acquire", slow_acquire)
    with P.app.test_client() as c:
        c.post("/text", json={"text": "what is this", "conversation_id": "web_lock", "context": GM},
               environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert seen["received_at"] is not None and seen["called_at"] - seen["received_at"] >= 0.15


def test_a_turn_not_from_a_client_request_reads_as_before(P, monkeypatch):
    # the native server's after-call answer runs text_turn itself, with no request and no page: as before (voice parity
    # is the next PR), never a "no page came with it" refusal
    _setup(P, monkeypatch)
    code, _ = P.text_turn("What am I looking at?", "native_after_call", principal="fleet", record=False)
    tool = "\n".join(str(m.get("content") or "") for m in P._test_seen[-1] if m.get("role") == "tool")
    assert code == 200 and f"approval {A}" in tool and surface.REFUSALS["no_context"] not in tool


def test_no_log_line_carries_the_screens_content(P, monkeypatch, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    _setup(P, monkeypatch)
    _ask(P, "web_logs", APPROVAL_B)
    voice_turn = {"conversation_id": "call_v2", "principal": "fleet", "step": None, "started": time.time()}
    P._as_turn(voice_turn, P.execute_tool, "read_screen_context", {})
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "apr_synthB" not in text and A not in text and "Synthetic card" not in text
