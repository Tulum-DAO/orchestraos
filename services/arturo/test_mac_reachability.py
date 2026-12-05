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
    mod._mac_reachable_cache["ts_checked"] = 0
    monkeypatch.setattr(ps, "_tailscale_json", lambda: None)
    assert mod._mac_status_word() == "status unknown"                  # never a guessed OFFLINE
    mod.MAC_IP = ""
    mod._mac_reachable_cache["ts_checked"] = 0
    assert mod._mac_status_word() == "not configured"


def test_a_peer_with_no_online_field_is_unknown_not_offline(monkeypatch, tmp_path):
    # codex r1: a matching peer without "Online" read as offline, so ssh was refused
    mod = _load_proxy(monkeypatch, tmp_path)
    monkeypatch.setattr(ps, "_tailscale_json", lambda: json.dumps({"Peer": {"k": {"TailscaleIPs": [MAC]}}}))
    ran = _ssh_recorder(monkeypatch, mod)
    assert mod._mac_status_word() == "status unknown"
    assert mod.ssh_mac("echo ok") == (True, "ok") and ran


def test_concurrent_requests_run_one_lookup(monkeypatch, tmp_path):
    # codex r1: the threaded server launched one tailscale per request on an expired cache
    import threading
    import time
    mod = _load_proxy(monkeypatch, tmp_path)
    calls = []

    def slow():
        calls.append(1)
        time.sleep(0.3)
        return _tailscale(True)()
    monkeypatch.setattr(ps, "_tailscale_json", slow)
    threads = [threading.Thread(target=mod._mac_refresh) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
    assert mod._mac_status_word() == "ONLINE"


def test_a_late_ssh_never_moves_the_tailscale_clock_back(monkeypatch, tmp_path):
    # codex r2: an ssh started at 1110 and finishing after a 1121 refresh reset the clock to 1110, so the
    # next tailscale lookup came 110 s later instead of 120
    mod = _load_proxy(monkeypatch, tmp_path)
    monkeypatch.setattr(ps, "_tailscale_json", _tailscale(True))
    mod._mac_refresh(now=1121)

    monkeypatch.setattr(mod.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(argv, 0, "ok", ""))
    monkeypatch.setattr(mod.time, "time", lambda: 1110)                 # the ssh's own start time
    mod._mac_reachable_cache["ts_checked"] = 1121                       # (the ssh's refresh check saw a fresh cache)
    mod.ssh_mac("echo ok")
    assert mod._mac_reachable_cache["ts_checked"] == 1121


def test_a_command_that_fails_on_the_mac_does_not_mark_it_offline(monkeypatch, tmp_path):
    # final gate: a reachable Mac whose command exits non-zero (a tmux miss) read "Mac: OFFLINE" and was refused 60 s
    mod = _load_proxy(monkeypatch, tmp_path)
    monkeypatch.setattr(ps, "_tailscale_json", _tailscale(True))
    codes = [1, 0]
    ran = []

    def run(argv, **k):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, codes.pop(0), "", "no session")
    monkeypatch.setattr(mod.subprocess, "run", run)
    assert mod.ssh_mac("tmux has-session -t x")[0] is False
    assert mod._mac_status_word() == "ONLINE"
    assert mod.ssh_mac("echo ok")[0] is True and len(ran) == 2


def test_ssh_that_cannot_connect_marks_the_mac_offline(monkeypatch, tmp_path):
    mod = _load_proxy(monkeypatch, tmp_path)
    monkeypatch.setattr(ps, "_tailscale_json", _tailscale(True))
    ran = []
    monkeypatch.setattr(mod.subprocess, "run",
                        lambda argv, **k: ran.append(argv) or subprocess.CompletedProcess(argv, 255, "", "refused"))
    assert mod.ssh_mac("echo ok")[0] is False
    assert mod._mac_status_word() == "OFFLINE"
    assert mod.ssh_mac("echo ok") == (False, "MAC_UNREACHABLE (cached)") and len(ran) == 1
