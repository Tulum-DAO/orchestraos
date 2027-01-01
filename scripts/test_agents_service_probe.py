"""/agents reads a registry seat with runtime "service" by its DECLARED probe (identity_store/status_reconcile.py
SERVICE_PROBES), not by the agent-CLI detector: a proxy that serves reads idle "Service up (port N)", not
stopped/offline. Agent seats are untouched. One `ss -ltn` snapshot per refresh. Fakes only: no tmux, no ss."""
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

SS_OUT = """State  Recv-Q Send-Q              Local Address:Port  Peer Address:Port Process
LISTEN 0      511                     127.0.0.1:7373       0.0.0.0:*
LISTEN 0      4096   100.64.0.9%tailscale0:5174       0.0.0.0:*
LISTEN 0      4096            [fd7a:115c::1]%tailscale0:9091          [::]:*
LISTEN 0      128                             *:8891             *:*
"""


@pytest.fixture
def G(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCH_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "path", [str(HERE), str(ROOT)] + list(sys.path))
    spec = importlib.util.spec_from_file_location("watch_gateway_service_probe", HERE / "watch_gateway.py")
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    monkeypatch.setattr(g, "ORCH_DIR", tmp_path)
    (tmp_path / "registry.json").write_text(json.dumps({"agents": {
        "second-brain-svc": {"runtime": "service", "tmux_session": "second-brain-svc"},   # port 7373, pane
        "fable5-serve": {"runtime": "service", "tmux_session": "fable5-serve"},           # port 5174, no pane
        "arturo-proxy": {"runtime": "service", "tmux_session": "arturo-proxy"},           # port 5071: nothing there
        "telegram-router": {"runtime": "service", "tmux_session": "telegram-router"},     # pane_process probe
        "grok-bot": {"runtime": "service", "tmux_session": "grok-bot"},                   # no declared probe
        "dev-demo": {"runtime": "claude", "tmux_session": "dev-demo"},                    # an agent seat
    }}))
    detector = {"second-brain-svc": {"state": "stopped", "activity": "No claude process running",
                                     "confidence": "high", "pending_menu": {"kind": "menu"}},
                "telegram-router": {"state": "stopped", "activity": "No claude process running"},
                "dev-demo": {"state": "stopped", "activity": "No claude process running",
                             "confidence": "high", "pending_menu": {"kind": "menu"}}}
    monkeypatch.setattr(g, "_agent_status", lambda: types.SimpleNamespace(get_agent_status=lambda s: detector[s]))
    monkeypatch.setattr(g, "_tmux_session_names", lambda: list(detector))
    monkeypatch.setattr(g, "_live_voice_call", lambda: None)
    monkeypatch.setattr(g, "_reap_absent_instances", lambda *a: None)
    for name in ("_stamp_recency_and_subagents", "_stamp_last_user_message", "_stamp_lineage", "_stamp_org"):
        monkeypatch.setattr(g, name, lambda *a, **k: None)
    monkeypatch.setattr(g, "_pending_cards_by_author", lambda: {})
    g._ss = [types.SimpleNamespace(returncode=0, stdout=SS_OUT)]
    g._ss_calls = []

    def fake_run(argv, *a, **k):
        if argv[:2] == ["ss", "-ltn"]:
            g._ss_calls.append(argv)
            return g._ss[0]
        raise AssertionError(f"unexpected subprocess {argv}")
    monkeypatch.setattr("subprocess.run", fake_run)
    g._panes = {"telegram-router"}
    g._real_pane_has_child = g._pane_has_child
    monkeypatch.setattr(g, "_pane_has_child", lambda tmux: tmux in g._panes)
    return g


def _rows(g):
    return {r["id"]: r for r in g.compute_agents()}


def test_listening_ports_parses_every_address_shape(G):
    assert G._listening_ports() == {7373, 5174, 9091, 8891}


def test_a_serving_service_reads_up_not_stopped(G):
    r = _rows(G)
    assert (r["second-brain-svc"]["state"], r["second-brain-svc"]["activity"]) == ("idle", "Service up (port 7373)")
    assert r["second-brain-svc"]["chip"]["kind"] == "service"
    assert r["second-brain-svc"]["chip"]["status"] == "idle"


def test_a_service_with_no_pane_reads_up_by_its_port(G):
    r = _rows(G)["fable5-serve"]
    assert (r["state"], r["activity"], r["chip"]["status"]) == ("idle", "Service up (port 5174)", "idle")


def test_a_service_whose_port_is_closed_reads_down(G):
    r = _rows(G)["arturo-proxy"]
    assert (r["state"], r["activity"], r["chip"]["status"]) == ("offline", "Service down (port 5071)", "down")


def test_a_pane_process_probe_reads_the_pane(G):
    assert _rows(G)["telegram-router"]["activity"] == "Service up (its pane process)"
    G._panes.clear()
    r = _rows(G)["telegram-router"]
    assert (r["state"], r["activity"]) == ("offline", "Service down (its pane process)")


def test_a_service_with_no_declared_probe_is_never_guessed_up(G):
    r = _rows(G)["grok-bot"]
    assert (r["state"], r["activity"], r["chip"]["status"]) == ("offline", "No declared probe", "down")


def test_an_agent_seat_keeps_the_detector_reading(G):
    r = _rows(G)["dev-demo"]
    assert (r["state"], r["activity"]) == ("stopped", "No claude process running")


def test_one_ss_snapshot_per_refresh(G):
    _rows(G)
    assert len(G._ss_calls) == 1


def test_ss_failing_reads_no_service_up(G):
    G._ss[0] = types.SimpleNamespace(returncode=1, stdout="")
    r = _rows(G)
    assert r["second-brain-svc"]["state"] == "offline"
    assert r["fable5-serve"]["activity"] == "Service down (port 5174)"


def test_the_probe_replaces_the_detector_menu_flag_and_confidence(G):
    r = _rows(G)["second-brain-svc"]
    assert "has_pending_menu" not in r and r["confidence"] == "probe"
    agent = _rows(G)["dev-demo"]
    assert agent["has_pending_menu"] is True and agent["confidence"] == "high"   # agent rows: detector fields as read


def test_a_sessionless_service_row_never_gains_a_confidence_key(G):
    # The API (agent-status.ts) reads a row WITH confidence as a live tmux session and marks it alive.
    rows = _rows(G)
    for seat in ("fable5-serve", "arturo-proxy", "grok-bot"):
        assert "confidence" not in rows[seat], seat


def test_the_real_pane_probe_lists_every_window_of_the_exact_session(G, monkeypatch):
    calls = []
    monkeypatch.setattr(G, "_tmux", lambda *a, **k: calls.append(a) or types.SimpleNamespace(stdout="111\n222\n"))

    def run(argv, *a, **k):
        assert argv[:2] == ["pgrep", "-P"], argv
        calls.append(tuple(argv))
        return types.SimpleNamespace(stdout="4242\n" if argv[2] == "222" else "")
    monkeypatch.setattr("subprocess.run", run)
    assert G._real_pane_has_child("telegram-router") is True
    assert calls == [("list-panes", "-s", "-t", "=telegram-router:", "-F", "#{pane_pid}"),
                     ("pgrep", "-P", "111"), ("pgrep", "-P", "222")]
    monkeypatch.setattr("subprocess.run", lambda argv, *a, **k: types.SimpleNamespace(stdout=""))
    assert G._real_pane_has_child("telegram-router") is False         # panes, but no child process


def test_the_real_pane_probe_reads_down_and_says_why_on_error(G, monkeypatch, capsys):
    def boom(*a, **k):
        raise OSError("no tmux")
    monkeypatch.setattr(G, "_tmux", boom)
    assert G._real_pane_has_child("telegram-router") is False
    assert "pane probe telegram-router: OSError" in capsys.readouterr().out


def test_an_import_failure_is_printed_once(G, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "scripts.identity_store.status_reconcile", None)
    _rows(G)
    _rows(G)
    assert capsys.readouterr().out.count("service probes skipped") == 1
    assert _rows(G)["second-brain-svc"]["state"] == "stopped"           # rows stay as the detector read them


def test_a_newer_hook_event_does_not_overwrite_the_probe(G):
    rows = G.compute_agents()
    svc = next(r for r in rows if r["id"] == "second-brain-svc")
    assert "state_read_at" not in svc
    out = G.overlay_hook_events(rows, lambda sess, read_at: {"state": "working", "ts": 9e9})
    got = next(r for r in out if r["id"] == "second-brain-svc")
    assert (got["state"], got["activity"]) == ("idle", "Service up (port 7373)")
