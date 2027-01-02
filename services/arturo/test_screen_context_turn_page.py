"""RED-first (a real call, then a typed turn, 2027-01-02): a phone call ended on an approval card; the operator moved to
an agent's chat and typed "what am I looking at". The turn carried its page (route /agent/gm, entity agent:gm), but
read_screen_context read the stored surface report, which still held the approval the app reported during the call,
and Arturo described that card. A typed turn's own page is the latest screen: read_screen_context answers from it.
A turn with no page (a voice turn) reads the stored surface report exactly as before."""
import json
import time
import types

from services.arturo import surface
from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared fixture

APPROVAL = {"id": "apr_1", "question": "Draft a corrected invite?"}


def _gw(path):
    if path.startswith("/approvals/"):
        return APPROVAL
    if path.startswith("/agent-screen"):
        return {"pane": "gm is idle"}
    if path == "/agents":
        return {"agents": [{"session": "gm", "state": "idle", "activity": "waiting"}]}
    return None


def _surface(tmp_path):
    p = tmp_path / "active-surface.json"
    p.write_text(json.dumps({"devices": {}, "current": {"route": "/approvals/apr_1", "device": "ios",
                                                        "focused": {"kind": "approval", "id": "apr_1"},
                                                        "updated_at": time.time()}}))
    return p


def test_the_turns_own_page_wins_over_the_stored_surface(tmp_path):
    cur = surface.page_current({"route": "/agent/gm", "entityKind": "agent", "entityId": "gm"})
    out = surface.resolve_screen(_surface(tmp_path), gw_get=_gw, current=cur)
    assert "agent 'gm'" in out and "apr_1" not in out


def test_a_plural_entity_kind_from_the_dashboard_resolves(tmp_path):
    cur = surface.page_current({"route": "/approvals", "entityKind": "approvals", "entityId": "apr_9"})
    assert cur["focused"] == {"kind": "approval", "id": "apr_9"}
    assert "approval apr_9" in surface.resolve_screen(tmp_path / "none.json", gw_get=lambda p: {"id": "apr_9"},
                                                       current=cur)


def test_no_page_reads_the_stored_surface_as_before(tmp_path):
    assert surface.page_current(None) is None and surface.page_current({"entityKind": "agent"}) is None
    out = surface.resolve_screen(_surface(tmp_path), gw_get=_gw, current=None)
    assert "approval apr_1" in out


def test_a_typed_turn_reads_the_page_it_came_from(P, monkeypatch):
    P.ARTURO_STATE.mkdir(parents=True, exist_ok=True)
    _surface(P.ARTURO_STATE)
    monkeypatch.setattr(surface, "_gw_get", lambda path, timeout=None: _gw(path))
    calls = []
    call = types.SimpleNamespace(id="tc1", type="function",
                                 function=types.SimpleNamespace(name="read_screen_context", arguments="{}"))

    def complete(model=None, messages=None, **kw):
        calls.append(messages)
        if len(calls) == 1:
            return P._brain.make_response("", [call], "tool_calls")
        return P._brain.make_response("You're on gm's chat.", None, "stop")
    P.brain = types.SimpleNamespace(kind="test", model="default", complete=complete,
                                    describe=lambda: {"kind": "test", "model": "default"})
    code, body = P.text_turn("what am I looking at", "cs9", principal="fleet",
                             context={"route": "/agent/gm", "entityKind": "agent", "entityId": "gm"})
    assert code == 200
    result = "\n".join(str(m.get("content") or "") for m in calls[-1] if m.get("role") == "tool")
    assert "agent 'gm'" in result and "apr_1" not in result, result


def test_the_turns_entity_wins_over_a_stored_voice_focus_on_a_list_route(tmp_path):
    focus = tmp_path / "focus.json"
    surface.assert_focus({"kind": "approval", "id": "apr_A"}, "voice", focus_path=focus)
    cur = surface.page_current({"route": "/approvals", "entityKind": "approvals", "entityId": "apr_B"})
    out = surface.resolve_screen(_surface(tmp_path), gw_get=lambda p: {"id": p.rsplit("/", 1)[-1]}, focus_path=focus,
                                 current=cur)
    assert "approval apr_B" in out and "apr_A" not in out
