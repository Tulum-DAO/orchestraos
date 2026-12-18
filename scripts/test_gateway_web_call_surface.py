"""A dashboard call's page ({route, focusedEntity}) becomes the `web` device's surface, which the voice brain's
screen readout and read_screen_context read."""
import json

import scripts.watch_gateway as G
from services.arturo import surface


def _paths(tmp_path, monkeypatch):
    sp = tmp_path / "arturo" / "active-surface.json"
    monkeypatch.setattr(G, "SURFACE_PATH", sp)
    monkeypatch.setattr(G, "VOICE_CALLS_DIR", tmp_path / "voice-calls")
    return sp


def test_the_call_page_is_the_web_surface(tmp_path, monkeypatch):
    sp = _paths(tmp_path, monkeypatch)
    assert G._record_web_call_surface("/agents", "agents:ops-1", "00000000-0000-4000-8000-0000000000bb")
    cur = json.loads(sp.read_text())["current"]
    assert cur["device"] == "web" and cur["route"] == "/agents"
    assert cur["focused"] == {"kind": "agent", "id": "ops-1"}        # the route's plural kind, normalized
    assert 'OPERATOR\'S SCREEN: /agents — "viewing agent ops-1"' in surface.readout_line(sp)
    assert list((tmp_path / "voice-calls").glob("vc_client_*.surface.jsonl"))    # the call's sidecar


def test_the_screen_tool_resolves_an_overlay_agent_on_a_bare_route(tmp_path, monkeypatch):
    sp = _paths(tmp_path, monkeypatch)
    G._record_web_call_surface("/agents", "agent:ops-1")
    seen = []
    out = surface.resolve_screen(sp, gw_get=lambda p: seen.append(p) or None, focus_path=tmp_path / "none.json")
    assert "agent 'ops-1'" in out and any("session=ops-1" in p for p in seen)


def test_a_bad_page_is_ignored(tmp_path, monkeypatch):
    sp = _paths(tmp_path, monkeypatch)
    assert not G._record_web_call_surface("agents", None)
    assert not G._record_web_call_surface(None, None)
    assert not sp.exists()
    G._record_web_call_surface("/", "garbage")
    assert json.loads(sp.read_text())["current"]["focused"] is None


# ---- a private call (services/arturo/private_scope.py) keeps no page sidecar ---------------------------------------
def test_a_private_call_keeps_no_sidecar_but_the_screen_still_reads(tmp_path, monkeypatch):
    import os
    import pytest
    PS = pytest.importorskip("services.arturo.private_scope")
    sp = _paths(tmp_path, monkeypatch)
    monkeypatch.setattr(G, "_SURFACE_PRIVATE_CONVS", {})
    cid = "00000000-0000-4000-8000-0000000000cc"
    PS.mark_calls([cid, PS.journal_id(cid)], "app")
    assert G._record_web_call_surface("/agents", "agents:ops-1", cid)
    assert json.loads(sp.read_text())["current"]["route"] == "/agents"     # the live screen readout is unchanged
    assert not list((tmp_path / "voice-calls").glob("vc_client_*.surface.jsonl"))
    os.unlink(PS.marker_path())                                              # private stays private for the call
    G._record_web_call_surface("/agents", "agents:ops-1", cid)
    assert not list((tmp_path / "voice-calls").glob("vc_client_*.surface.jsonl"))


def test_an_unreadable_marker_writes_no_sidecar(tmp_path, monkeypatch):
    import os
    import pytest
    PS = pytest.importorskip("services.arturo.private_scope")
    _paths(tmp_path, monkeypatch)
    monkeypatch.setattr(G, "_SURFACE_PRIVATE_CONVS", {})
    os.mkdir(PS.marker_path())
    G._record_web_call_surface("/agents", "agents:ops-1", "00000000-0000-4000-8000-0000000000dd")
    assert not list((tmp_path / "voice-calls").glob("vc_client_*.surface.jsonl"))
