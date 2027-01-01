"""A send to a wordless service seat (runtime "service" with a declared port or pane probe and no inbox: a proxy or
daemon registered as a seat) is refused at the gateway's /agent-message with one plain line: nothing is typed into
its pane and nothing is held. Every other seat, a service with no probe included (it may read mail by its own
doorbell), goes on to the normal send path. Fakes only: no tmux, no store."""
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
        "daemon-svc": {"runtime": "service", "tmux_session": "daemon-svc"},                  # no pane (systemd)
        "bot-demo": {"runtime": "service", "machine": "external", "tmux_session": "bot-demo",
                     "contact": {"inbox": "bot-demo", "wake": "webhook"}},                  # reads fleet mail
        "hook-demo": {"runtime": "service", "tmux_session": "hook-demo", "contact": {"inbox": "hook-demo"}},
        "mail-demo": {"runtime": "service", "machine": "vps", "status": "parked", "tmux_session": "mail-demo"},
        "ext-demo": {"runtime": "service", "machine": "external", "tmux_session": "ext-demo"},   # no probe entry
        "dev-demo": {"runtime": "claude", "tmux_session": "dev-demo"}}}))
    monkeypatch.setattr(G, "ORCH_DIR", tmp_path)
    from scripts.identity_store import status_reconcile as SR
    monkeypatch.setattr(SR, "SERVICE_PROBES", {"demo-svc": {"port": 7001}, "proxy-seat": {"port": 7002},
                                               "daemon-svc": {"port": 7003}, "hook-demo": {"port": 7004},
                                               "bot-demo": {"pane_process": True}})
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
    assert status == 409
    line = "This is a service, not an agent: it can't read messages."
    assert body == {"ok": False, "delivered": False, "reason": "service_seat", "error": line, "detail": line,
                    "activity": line}
    assert gw == []


def test_a_service_seat_is_found_by_its_tmux_session_too(gw):
    status, body = _send("proxy-pane")
    assert (status, body["reason"]) == (409, "service_seat") and gw == []


def test_an_agent_seat_goes_on_to_the_send_path(gw):
    status, _ = _send("dev-demo")
    assert status == 200 and len(gw) == 1 and gw[0][0] == "dev-demo"


def test_no_registry_means_no_seat_is_a_service(gw, monkeypatch, tmp_path):
    (tmp_path / "registry.json").unlink()
    assert G._service_seat_for("demo-svc") is None
    assert G._service_seat_for("dev-demo") is None


def test_a_service_with_no_pane_is_refused_before_no_such_session(gw):
    status, body = _send("daemon-svc")
    assert (status, body["reason"]) == (409, "service_seat") and gw == []


def test_an_external_service_with_a_mailbox_is_not_refused(gw):
    # runday / grok-bot shape: machine external + a contact inbox woken by its own webhook. It reads words.
    assert G._service_seat_for("bot-demo") is None
    assert G._service_seat_for("hook-demo") is None
    assert G._service_seat_for("ext-demo") is None
    status, body = _send("bot-demo")
    assert body.get("reason") != "service_seat"


def test_the_map_is_rebuilt_only_when_the_registry_changes(gw, monkeypatch, tmp_path):
    assert G._service_seat_for("demo-svc") == "demo-svc"
    calls = []
    real = G._load_json
    monkeypatch.setattr(G, "_load_json", lambda p: calls.append(p) or real(p))
    G._service_seat_for("demo-svc"); G._service_seat_for("dev-demo")
    assert calls == []
    reg = json.loads((tmp_path / "registry.json").read_text())
    reg["agents"]["demo-svc"]["runtime"] = "claude"
    (tmp_path / "registry.json").write_text(json.dumps(reg) + "    ")   # a different size (same inode, maybe same tick)
    assert G._service_seat_for("demo-svc") is None and len(calls) == 1


def test_a_service_with_no_declared_probe_is_never_refused(gw):
    # friday's shape: runtime service on this host, parked, no contact, no probe. It may read mail by its own
    # doorbell, so there is no positive evidence that it is wordless.
    assert G._service_seat_for("mail-demo") is None
    status, body = _send("mail-demo")
    assert body.get("reason") != "service_seat"


def test_no_probe_table_refuses_nothing_and_says_so_once(gw, monkeypatch, caplog):
    import logging
    monkeypatch.setitem(sys.modules, "scripts.identity_store.status_reconcile", None)
    monkeypatch.setattr(G, "_WORDLESS_WARNED", [])
    with caplog.at_level(logging.WARNING):
        assert G.is_wordless_service("demo-svc", {"runtime": "service"}) is False
        assert G.is_wordless_service("demo-svc", {"runtime": "service"}) is False
    assert sum("service-seat refusal off" in r.getMessage() for r in caplog.records) == 1
