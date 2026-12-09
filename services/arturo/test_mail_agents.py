"""A call on 12-08 could not message a service agent ("I need its exact seat or session name"): it runs from its own
webhook with no session, so the resolver offered to revive it instead of sending. An agent a message reaches with no
session (contact inbox, external machine) gets agent_message; a seat that needs a pane still does not, and neither does
a bare service (a dashboard or a gateway reads no mail)."""
import importlib.util
import pathlib

import pytest

DIR = [
    {"id": "mailbot", "name": "mailbot", "aliases": [], "alive": False},
    {"id": "qa-demo", "name": "qa-demo", "aliases": [], "alive": False, "resumable": True},
]
REGISTRY = {"agents": {
    "mailbot": {"machine": "external", "runtime": "service", "contact": {"how": "fleet mail", "inbox": "mailbot"}},
    "svc": {"machine": "vps", "runtime": "service"},
    "qa-demo": {"machine": "vps", "runtime": "claude"},
}}


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("arturo_proxy_mail", pathlib.Path("services/arturo/arturo-proxy.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def run(mod, monkeypatch):
    from scripts.identity_store import seat_resolve as sr
    monkeypatch.setattr(sr, "load_directory", lambda *a, **k: DIR)
    monkeypatch.setattr(sr, "_live_tmux_sessions", lambda: set())
    monkeypatch.setattr(mod, "_mail_agents", lambda registry=None: mod.__dict__["_mail_agents_real"](REGISTRY))
    seen = []
    monkeypatch.setattr(mod, "_execute_tool_raw", lambda name, args, user_turns=None: seen.append((name, dict(args))) or f"ran {name}")
    monkeypatch.setattr(mod, "_watch_agent_work", lambda name, args, out: out)
    return lambda name, **args: (mod._execute_tool_impl(name, args), seen[-1][1] if seen else None)


@pytest.fixture(autouse=True)
def keep_real(mod):
    mod.__dict__.setdefault("_mail_agents_real", mod._mail_agents)


def test_mail_agents_come_from_the_registry(mod):
    assert mod._mail_agents(REGISTRY) == ["mailbot"]                       # "svc" is a bare service: no inbox
    assert mod._mail_agents({"agents": {"x": {"runtime": "claude", "machine": "vps"}}}) == []


def test_agent_message_reaches_a_mailbox_agent_with_no_session(run):
    out, args = run("agent_message", from_agent="arturo", to_agent="mailbot", subject="the client's URLs", body="?")
    assert out == "ran agent_message" and args["to_agent"] == "mailbot"


def test_a_pane_seat_is_still_offered_revival_and_inject_still_needs_a_pane(run):
    out, _ = run("agent_message", to_agent="qa-demo", subject="x")
    assert out.startswith("NOT SENT: qa-demo exists but is not running")
    out, _ = run("inject_message", session_name="mailbot", message="hi")
    assert out.startswith("NOT SENT")


def test_list_agents_names_the_mailbox_agents(mod):
    text = mod._list_agents_text([{"agent_id": "gm", "tier": "T0", "role": "manager"}], {"gm"}, set(),
                                 detect=lambda aid: "idle", mail_agents=["mailbot"])
    assert "Reachable by message with no session (agent_message): mailbot" in text
