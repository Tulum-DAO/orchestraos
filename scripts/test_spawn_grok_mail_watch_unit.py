"""spawn-agent.sh starts a grok seat's mail wake as the user unit grok-mail-watch@<seat>, not a bare process.

The fleet beat keeps one grok-mail-watch@<root> unit per live grok root and judges a seat by that unit. A
bare `setsid nohup` watcher from spawn is invisible to it, so a seat spawned here carried a watcher the
beat could not see or stop. Where the unit template is installed, spawn starts the unit (with the user
bus env, which a tmux/cron shell may lack); where it is not (a fresh install), it keeps the detached
process, so no install loses its mail wake. Fail-soft either way: the spawn never fails on the watcher.
"""
import json
import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _shims(tmp_path, unit_installed=True, start_rc=0):
    """Fake systemctl + a python3 that logs grok_mail_watch.py launches and passes everything else on."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    real_py = subprocess.run(["bash", "-c", "command -v python3"], capture_output=True, text=True).stdout.strip()
    (bin_dir / "systemctl").write_text(f"""#!/bin/bash
echo "systemctl $* XDG=$XDG_RUNTIME_DIR DBUS=$DBUS_SESSION_BUS_ADDRESS" >> "{log}"
[[ "$2" == cat ]] && exit {0 if unit_installed else 1}
[[ "$2" == start ]] && exit {start_rc}
exit 0
""")
    (bin_dir / "python3").write_text(f"""#!/bin/bash
case "$*" in *grok_mail_watch.py*) echo "bare $*" >> "{log}"; exit 0;; esac
exec "{real_py}" "$@"
""")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    return bin_dir, log


def _run(tmp_path, bin_dir, extra_env=None):
    tree = tmp_path / "tree"
    (tree / "state").mkdir(parents=True, exist_ok=True)
    reg = tree / "registry.json"
    reg.write_text(json.dumps({"agents": {}}))
    env = dict(os.environ, ORCHESTRA_DIR=str(tree), REGISTRY=str(reg), NTFY_TOKEN_FILE="/nonexistent",
               PATH=f"{bin_dir}:{os.environ['PATH']}")
    for k in ("TMUX", "TMUX_PANE", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "ORCHESTRA_GROK_MAIL_WATCH"):
        env.pop(k, None)
    env.update(extra_env or {})
    # $0 is not the script path, so spawn-agent.sh's main guard stays off when sourced.
    return subprocess.run(["bash", "-c", 'source "$1"; start_grok_mail_watch grok-seat-x grok-seat-x; echo rc=$?',
                           "spawn-test", str(ROOT / "spawn-agent.sh")],
                          capture_output=True, text=True, cwd=ROOT, env=env, timeout=30)


def _calls(log, want_bare=False):
    # the bare fallback is detached: give it a moment to land
    for _ in range(40):
        text = log.read_text() if log.exists() else ""
        if not want_bare or "bare " in text:
            return text
        time.sleep(0.05)
    return text


def test_installed_unit_is_started_with_the_user_bus_env_and_no_bare_process(tmp_path):
    bin_dir, log = _shims(tmp_path)
    r = _run(tmp_path, bin_dir)
    assert "rc=0" in r.stdout, r.stderr
    time.sleep(0.3)
    calls = _calls(log)
    uid = os.getuid()
    assert (f"systemctl --user start grok-mail-watch@grok-seat-x.service XDG=/run/user/{uid} "
            f"DBUS=unix:path=/run/user/{uid}/bus") in calls, calls
    assert "bare " not in calls, calls


def test_a_set_user_bus_env_is_kept(tmp_path):
    bin_dir, log = _shims(tmp_path)
    _run(tmp_path, bin_dir, {"XDG_RUNTIME_DIR": "/run/user/4242", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x/bus"})
    assert "start grok-mail-watch@grok-seat-x.service XDG=/run/user/4242 DBUS=unix:path=/x/bus" in _calls(log)


def test_no_unit_installed_keeps_the_detached_watcher(tmp_path):
    bin_dir, log = _shims(tmp_path, unit_installed=False)
    r = _run(tmp_path, bin_dir)
    assert "rc=0" in r.stdout, r.stderr
    calls = _calls(log, want_bare=True)
    assert "bare " in calls and "--agent grok-seat-x --session grok-seat-x" in calls, calls
    assert "--user start" not in calls, calls


def test_a_failed_unit_start_never_fails_the_spawn_and_starts_no_bare_copy(tmp_path):
    bin_dir, log = _shims(tmp_path, start_rc=5)
    r = _run(tmp_path, bin_dir)
    assert "rc=0" in r.stdout, r.stderr
    assert "not started" in (r.stdout + r.stderr)
    time.sleep(0.3)
    assert "bare " not in _calls(log)


def test_opt_out_starts_nothing(tmp_path):
    bin_dir, log = _shims(tmp_path)
    r = _run(tmp_path, bin_dir, {"ORCHESTRA_GROK_MAIL_WATCH": "0"})
    assert "rc=0" in r.stdout, r.stderr
    time.sleep(0.3)
    assert _calls(log) == ""
