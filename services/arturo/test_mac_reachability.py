"""The relay reads whether the Mac is up from tailscale, not from mac-heartbeat.json: nothing has written
that file since 2026-09-21, so every Mac command was refused as "unreachable (cached)" and the knowledge
answer said "Mac: OFFLINE" while the Mac was online."""
import importlib.util
import json
import pathlib
import subprocess

from services.arturo import pipeline_status as ps
from services.arturo.conftest import as_fleet

MAC = "100.64.0.7"


def _load_proxy(monkeypatch, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "mac-heartbeat.json").write_text(json.dumps({"status": "online", "last_check": "2026-09-21T16:02:00Z"}))
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))                    # a stale heartbeat, as on the live install
    spec = importlib.util.spec_from_file_location("arturo_proxy_mac", pathlib.Path("services/arturo/arturo-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.MAC_IP, mod.MAC_USER = MAC, "someone"
    return as_fleet(mod)


def _tailscale(online):
    return lambda: json.dumps({"Peer": {"k": {"HostName": "laptop", "TailscaleIPs": [MAC], "Online": online}}})


def _ssh_recorder(monkeypatch, mod):
    ran = []

    def run(argv, **k):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, "ok", "")
    monkeypatch.setattr(mod.subprocess, "run", run)
    return ran


def test_an_online_mac_is_tried_whatever_the_old_heartbeat_says(monkeypatch, tmp_path):
    mod = _load_proxy(monkeypatch, tmp_path)
    monkeypatch.setattr(ps, "_tailscale_json", _tailscale(True))
    ran = _ssh_recorder(monkeypatch, mod)
    assert mod.ssh_mac("echo ok") == (True, "ok")
    assert ran and ran[0][0] == "ssh"


def test_an_offline_mac_is_refused_without_an_ssh_wait(monkeypatch, tmp_path):
    mod = _load_proxy(monkeypatch, tmp_path)
    monkeypatch.setattr(ps, "_tailscale_json", _tailscale(False))
    ran = _ssh_recorder(monkeypatch, mod)
    ok, out = mod.ssh_mac("echo ok")
    assert not ok and "MAC_UNREACHABLE" in out
    assert ran == []


def test_a_tailscale_that_cannot_tell_lets_ssh_decide(monkeypatch, tmp_path):
    mod = _load_proxy(monkeypatch, tmp_path)
    monkeypatch.setattr(ps, "_tailscale_json", lambda: None)            # missing or hung: unknown, never "offline"
    ran = _ssh_recorder(monkeypatch, mod)
    assert mod.ssh_mac("echo ok") == (True, "ok")
    assert ran


def test_the_knowledge_line_says_what_tailscale_says(monkeypatch, tmp_path):
    mod = _load_proxy(monkeypatch, tmp_path)
    monkeypatch.setattr(ps, "_tailscale_json", _tailscale(True))
    assert mod._mac_status_word() == "ONLINE"
    mod._mac_reachable_cache["checked"] = 0
    monkeypatch.setattr(ps, "_tailscale_json", lambda: None)
    assert mod._mac_status_word() == "status unknown"                  # never a guessed OFFLINE
    mod.MAC_IP = ""
    mod._mac_reachable_cache["checked"] = 0
    assert mod._mac_status_word() == "not configured"
