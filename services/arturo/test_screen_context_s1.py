"""ARTURO-V3 P1.1 slice S1 (playbook section E.1): both text paths, streaming included, bind the validated send-time page
or an EXPLICIT dismissal to the immutable turn, and read_screen_context answers from that turn only.

What was still open after #1087 (survey 2027-01-02):
- a dismissal never reached the server: the client dropped its context, so "I dismissed the screen" and "sent from
  outside the app" were one refusal (no_context). The wire form is now {"dismissed": true}; it refuses as dismissed;
- the streaming path was tested only on its happy path (no missing / dismissed / expired / names-nothing cases);
- the GM page with no id ("/agent", the dashboard's AgentPage defaults to gm) named nothing;
- the bound page was a shallow copy (the request's nested cards stayed shared with the turn);
- a turn that did not come from a client request (the native after-call answer, deep-think runs) still read the
  install-wide surface report and the stored voice focus: never the authority, never the fallback (section E.1).
Synthetic cards only; the fixtures are the request-bound suite's (a poisoned active-surface.json + focus.json).
"""
import time

import pytest

from services.arturo import surface
from services.arturo.test_screen_context_request_bound import A, GM, _ask, _setup
from services.arturo.test_text_turn_brain import P  # noqa: F401 — the shared fixture

DISMISSED = {"dismissed": True}


def _stream(P, monkeypatch, conv, page):
    """One /text/stream request with `page` as its context; returns what read_screen_context answered on that turn."""
    monkeypatch.setattr(P, "_stamped_principal", lambda req: "fleet")
    got = {}

    def fake_stream_turn(**kw):
        got["tool"] = kw["run_tools"]([{"name": "read_screen_context", "arguments": {}}])[0]["result"]
        yield {"event": "turn.end", "data": {"turn_id": "t", "conversation_id": conv, "reply_text": "ok",
                                             "tools_called": [], "brain": {}}}
    monkeypatch.setattr(P._text_stream, "stream_turn", fake_stream_turn)
    body = {"text": "what is this", "conversation_id": conv}
    if page is not None:
        body["context"] = page
    with P.app.test_client() as c:
        r = c.post("/text/stream", json=body)
        r.get_data()
    got["status"] = r.status_code
    return got


# ---- explicit dismissal ---------------------------------------------------------------------------------------------
def test_text_an_explicit_dismissal_refuses_as_dismissed_not_as_no_page(P, monkeypatch):
    fetched = _setup(P, monkeypatch)
    tool, _ = _ask(P, "web_dismissed", DISMISSED)
    assert fetched == [] and tool == surface.REFUSALS["dismissed"]
    assert tool != surface.REFUSALS["no_context"] and A not in tool


def test_text_a_dismissal_carrying_its_route_still_refuses_as_dismissed(P, monkeypatch):
    fetched = _setup(P, monkeypatch)
    tool, _ = _ask(P, "web_dismissed_route", dict(GM, dismissed=True))
    assert fetched == [] and tool == surface.REFUSALS["dismissed"]


def test_a_dismissed_screen_puts_nothing_of_the_page_in_the_prompt(P, monkeypatch):
    _setup(P, monkeypatch, tool=False)
    tool, prompt = _ask(P, "web_dismissed_prompt", dict(GM, dismissed=True))
    assert tool == "" and "[Context:" not in prompt and "entity=agent:gm" not in prompt


def test_stream_an_explicit_dismissal_refuses_as_dismissed(P, monkeypatch):
    fetched = _setup(P, monkeypatch)
    got = _stream(P, monkeypatch, "web_s_dismissed", DISMISSED)
    assert got["status"] == 200 and got["tool"] == surface.REFUSALS["dismissed"] and fetched == []


# ---- streaming parity with the text path ----------------------------------------------------------------------------
def test_stream_no_page_refuses_before_any_fetch(P, monkeypatch):
    fetched = _setup(P, monkeypatch)
    got = _stream(P, monkeypatch, "web_s_none", None)
    assert got["tool"] == surface.REFUSALS["no_context"] and fetched == []


def test_stream_an_expired_page_refuses_before_any_fetch(P, monkeypatch):
    monkeypatch.setattr(surface, "REQUEST_TTL_S", -1.0, raising=False)
    fetched = _setup(P, monkeypatch)
    got = _stream(P, monkeypatch, "web_s_old", GM)
    assert got["tool"] == surface.REFUSALS["expired"] and fetched == []


def test_stream_a_page_that_names_nothing_refuses_before_any_fetch(P, monkeypatch):
    fetched = _setup(P, monkeypatch)
    got = _stream(P, monkeypatch, "web_s_list", {"route": "/approvals"})
    assert "names nothing" in got["tool"] and A not in got["tool"] and fetched == []


# ---- the GM page, its alias and its overlay ---------------------------------------------------------------------------
@pytest.mark.parametrize("page", [
    {"route": "/agent"},                                              # AgentPage with no id = gm
    {"route": "/agent/"},
    {"route": "/agent/gm"},
    {"route": "/agents/gm"},
    {"route": "/agents", "entityKind": "agent", "entityId": "gm"},    # the chat overlay over the list
    {"route": "/approvals", "entityKind": "agents", "entityId": "gm"},
    {"route": "/", "entityKind": "agent", "entityId": "gm"},          # the overlay over Home
])
def test_every_form_of_the_gm_page_is_gm_on_the_text_path(P, monkeypatch, page):
    _setup(P, monkeypatch)
    tool, _ = _ask(P, f"web_gm_{abs(hash(str(page)))}", page)
    assert "agent 'gm'" in tool and A not in tool


@pytest.mark.parametrize("page", [{"route": "/agent"}, {"route": "/agents", "entityKind": "agent", "entityId": "gm"}])
def test_every_form_of_the_gm_page_is_gm_on_the_stream_path(P, monkeypatch, page):
    _setup(P, monkeypatch)
    got = _stream(P, monkeypatch, f"web_s_gm_{abs(hash(str(page)))}", page)
    assert "agent 'gm'" in got["tool"] and A not in got["tool"]


def test_the_voice_resolver_keeps_its_own_route_rules():
    assert surface.route_kind("/agent/gm") == (None, None) and surface.route_kind("/agent") == (None, None)


# ---- the bound page is the turn's own, fixed ---------------------------------------------------------------------------
def test_the_bound_page_shares_nothing_with_the_request():
    page = {"route": "/agent/gm", "entityKind": "agent", "entityId": "gm", "cards": [{"id": "c1"}]}
    bound = surface.bind_request_page(page, time.time())
    page["cards"].append({"id": "injected"})
    page["entityId"] = "other"
    assert [dict(c) for c in bound["page"]["cards"]] == [{"id": "c1"}] and bound["page"]["entityId"] == "gm"


def test_the_bound_page_cannot_be_changed_in_place():
    bound = surface.bind_request_page({"route": "/agent/gm", "cards": [{"id": "c1"}]}, time.time())
    with pytest.raises(TypeError):
        bound["page"]["route"] = "/approvals/x"
    with pytest.raises((TypeError, AttributeError)):
        bound["page"]["cards"].append({"id": "x"})


# ---- never the install-wide report or the stored focus ---------------------------------------------------------------
def test_a_server_run_turn_with_no_request_page_is_unavailable_not_the_install_wide_report(P, monkeypatch):
    # the native after-call answer runs text_turn itself with no request: section E.1 says never the fallback
    fetched = _setup(P, monkeypatch)
    code, _ = P.text_turn("What am I looking at?", "native_after_call", principal="fleet", record=False)
    tool = "\n".join(str(m.get("content") or "") for m in P._test_seen[-1] if m.get("role") == "tool")
    assert code == 200 and tool == surface.REFUSALS["no_request"] and fetched == [] and A not in tool


def test_a_deep_or_server_turn_tool_call_never_reads_the_surface_report(P, monkeypatch):
    fetched = _setup(P, monkeypatch)
    server_turn = {"conversation_id": "deep_1", "principal": "fleet", "step": None, "started": time.time()}
    out = P._as_turn(server_turn, P._execute_tool_impl, "read_screen_context", {})
    assert out == surface.REFUSALS["no_request"] and fetched == [] and A not in out
