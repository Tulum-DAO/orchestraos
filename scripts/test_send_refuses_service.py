"""A send to a registry seat whose runtime is "service" (a proxy or daemon registered as a seat) is refused at the
gateway's /agent-message with one plain line: nothing is typed into its pane and nothing is held. Every other seat
goes on to the normal send path. Fakes only: no tmux, no store."""
import asyncio
import importlib
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

G = importlib.import_module("watch_gateway")


@pytest.fixture
def gw(tmp_path, monkeypatch):
    (tmp_path / "registry.json").write_text(json.dumps({"agents": {
        "demo-svc": {"runtime": "service", "tmux_session": "demo-svc"},
        "proxy-seat": {"runtime": "service", "tmux_session": "proxy-pane"},
        "dev-demo": {"runtime": "claude", "tmux_session": "dev-demo"}}}))
    monkeypatch.setattr(G, "ORCH_DIR", tmp_path)
    monkeypatch.setattr(G, "_authorized", lambda request: True)
    monkeypatch.setattr(G, "_protected_refusal", lambda request, session: None)
    monkeypatch.setattr(G, "_headless_seat_for", lambda session: None)
    monkeypatch.setattr(G, "_tmux_session_names", lambda: {"demo-svc", "proxy-pane", "dev-demo"})
    typed = []
    monkeypatch.setattr(G, "verified_inject", lambda *a, **k: typed.append(a) or (True, {"verified": True}))
    return typed


def _send(session, text="hello"):
    class Req:
        headers = {}
        query = {}

        async def json(self):
            return {"session": session, "text": text}
    resp = asyncio.run(G.handle_agent_message(Req()))
    return resp.status, json.loads(resp.text)


def test_a_service_seat_is_refused_and_nothing_is_typed(gw):
    status, body = _send("demo-svc")
    assert status == 403
    assert body == {"ok": False, "delivered": False, "reason": "service_seat",
                    "error": "This is a service, not an agent: it can't read messages.",
                    "activity": "This is a service, not an agent: it can't read messages."}
    assert gw == []


def test_a_service_seat_is_found_by_its_tmux_session_too(gw):
    status, body = _send("proxy-pane")
    assert (status, body["reason"]) == (403, "service_seat") and gw == []


def test_an_agent_seat_goes_on_to_the_send_path(gw):
    status, _ = _send("dev-demo")
    assert status != 403 and len(gw) == 1 and gw[0][0] == "dev-demo"


def test_no_registry_means_no_seat_is_a_service(gw, monkeypatch, tmp_path):
    (tmp_path / "registry.json").unlink()
    assert G._service_seat_for("demo-svc") is None
    assert G._service_seat_for("dev-demo") is None
