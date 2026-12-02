"""A grok seat's directory is trusted before any pane exists.

An interactive grok process stops at a directory-trust question unless
$GROK_HOME/trusted_folders.toml (default ~/.grok) already has

    [folders."<absolute directory>"]
    trusted = true
    decided_at = <epoch seconds>

scripts/grok_trust.py writes that entry. spawn-agent.sh runs it for runtime=grok
before tmux new-session and refuses the spawn when it refuses.
"""
import json
import os
import stat
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
TOOL = HERE / "grok_trust.py"


@pytest.fixture
def box(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    grok = home / ".grok"
    seat = tmp_path / "work" / "seat"
    seat.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GROK_HOME", raising=False)
    return type("Box", (), {
        "home": home,
        "grok": grok,
        "cfg": grok / "trusted_folders.toml",
        "seat": seat,
        "tmp": tmp_path,
    })()


def trust(arg, env=None):
    return subprocess.run(
        [sys.executable, str(TOOL), str(arg)],
        capture_output=True, text=True, env=env or os.environ.copy(), timeout=30)


def folders(cfg: Path) -> dict:
    return tomllib.loads(cfg.read_text()).get("folders") or {}


def test_absent_path_is_added(box):
    r = trust(box.seat)
    assert r.returncode == 0, r.stderr
    real = os.path.realpath(box.seat)
    entry = folders(box.cfg)[real]
    assert entry["trusted"] is True
    assert isinstance(entry["decided_at"], int)
    assert abs(entry["decided_at"] - int(time.time())) <= 5
    assert stat.S_IMODE(os.stat(box.cfg).st_mode) == 0o600
    assert (box.grok / "trusted_folders.toml.lock").is_file()
    assert "trusted" in r.stderr


def test_running_twice_changes_nothing(box):
    assert trust(box.seat).returncode == 0
    first = box.cfg.read_bytes()
    mtime = os.stat(box.cfg).st_mtime_ns
    r = trust(box.seat)
    assert r.returncode == 0 and r.stderr == ""
    assert box.cfg.read_bytes() == first
    assert os.stat(box.cfg).st_mtime_ns == mtime


def test_GROK_HOME_is_honoured(box):
    alt = box.tmp / "alt-grok"
    env = dict(os.environ, GROK_HOME=str(alt))
    env.pop("HOME", None)
    env["HOME"] = str(box.home)
    assert trust(box.seat, env).returncode == 0
    assert os.path.realpath(box.seat) in folders(alt / "trusted_folders.toml")
    assert not box.cfg.exists()


@pytest.mark.parametrize("which", ["root", "home", "missing", "empty"])
def test_refuses_a_path_that_is_not_one_project_directory(box, which):
    box.grok.mkdir()
    box.cfg.write_text("enabled = true\n")
    before = box.cfg.read_bytes()
    arg = {
        "root": "/",
        "home": str(box.home),
        "missing": str(box.tmp / "nope"),
        "empty": "",
    }[which]
    r = trust(arg)
    assert r.returncode == 3, r.stderr
    assert r.stderr.startswith("grok_trust: refused: ")
    assert box.cfg.read_bytes() == before


def test_present_path_leaves_the_file_bytes_unchanged(box):
    box.grok.mkdir()
    real = os.path.realpath(box.seat)
    original = (
        f'[folders.{json.dumps(real)}]\n'
        'trusted = true\n'
        'decided_at = 10\n'
    )
    box.cfg.write_text(original)
    before = box.cfg.read_bytes()
    mtime = os.stat(box.cfg).st_mtime_ns
    r = trust(box.seat)
    assert r.returncode == 0, r.stderr
    assert r.stderr == ""
    assert box.cfg.read_bytes() == before
    assert os.stat(box.cfg).st_mtime_ns == mtime


def test_other_folders_are_preserved(box):
    box.grok.mkdir()
    other = box.tmp / "work" / "other"
    other.mkdir()
    original = (
        '# keep this comment\n'
        '[folders."/keep/this"]\n'
        'trusted = true\n'
        'decided_at = 10\n'
        '\n'
        '[notice]\n'
        'enabled = false\n'
    )
    box.cfg.write_text(original)
    assert trust(box.seat).returncode == 0
    text = box.cfg.read_text()
    assert text.startswith(original)
    data = tomllib.loads(text)
    assert data["folders"]["/keep/this"] == {"trusted": True, "decided_at": 10}
    assert data["notice"]["enabled"] is False
    assert data["folders"][os.path.realpath(box.seat)]["trusted"] is True
    assert trust(other).returncode == 0
    again = tomllib.loads(box.cfg.read_text())
    assert again["folders"]["/keep/this"]["decided_at"] == 10
    assert os.path.realpath(box.seat) in again["folders"]
    assert os.path.realpath(other) in again["folders"]


@pytest.mark.parametrize("bad", [
    "trusted = [\n",
    "folders = \"not-a-table\"\n",
])
def test_malformed_file_is_refused_and_not_written(box, bad):
    box.grok.mkdir()
    box.cfg.write_text(bad)
    before = box.cfg.read_bytes()
    r = trust(box.seat)
    assert r.returncode == 3, r.stderr
    assert "refused" in r.stderr
    assert box.cfg.read_bytes() == before


def _spawn_env(box, binn):
    env = {k: v for k, v in os.environ.items() if k not in (
        "TMUX", "PARENT_AGENT_ID", "AGENT_TIER", "AGENT_ROLE", "REGISTRY",
        "REGISTRY_PATH", "CODEX_HOME", "GROK_HOME", "ORCH_DIR",
        "IDENTITY_STORE_CUTOVER", "ORCHESTRA_VPS_HOSTNAME",
        "ORCHESTRA_MAC_TAILSCALE_IP", "ORCHESTRA_VPS_TAILSCALE_IP",
    )}
    env.update(
        PATH=f"{binn}:{env.get('PATH', '')}",
        HOME=str(box.home),
        ORCHESTRA_DIR=str(box.tmp / "data"),
        ORCHESTRA_CONFIG=str(box.tmp / "no-such-orchestra.toml"),
        AGENT_RUNTIME="grok",
        AGENT_MODEL="grok-4",
        ORCHESTRA_GROK_MAIL_WATCH="0",
        SEAT=str(box.seat),
        TMUX_SEEN=str(box.tmp / "tmux-seen.txt"),
    )
    return env


def _install_tmux_shim(box, binn):
    seen = box.tmp / "tmux-seen.txt"
    shim = binn / "tmux"
    shim.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  new-session)\n"
        "    python3 - <<'PY'\n"
        "import os, tomllib\n"
        "cfg = os.path.join(os.environ['HOME'], '.grok', 'trusted_folders.toml')\n"
        "seat = os.path.realpath(os.environ['SEAT'])\n"
        "try:\n"
        "    data = tomllib.load(open(cfg, 'rb'))\n"
        "    ok = data.get('folders', {}).get(seat, {}).get('trusted') is True\n"
        "except Exception:\n"
        "    ok = False\n"
        "open(os.environ['TMUX_SEEN'], 'w').write('trusted\\n' if ok else 'untrusted\\n')\n"
        "PY\n"
        "    exit 1\n"
        "    ;;\n"
        "  has-session) exit 1 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n"
    )
    shim.chmod(0o755)
    return seen


def _spawn_grok(box):
    data, binn = box.tmp / "data", box.tmp / "bin"
    (data / "state").mkdir(parents=True)
    binn.mkdir()
    (data / "registry.json").write_text(json.dumps({"agents": {"gx": {
        "name": "gx", "tier": "T1", "role": "worker", "runtime": "grok",
        "model": "grok-4", "tmux_session": "gx", "cwd": str(box.seat),
        "machine": "local"}}}))
    seen = _install_tmux_shim(box, binn)
    env = _spawn_env(box, binn)
    r = subprocess.run(
        ["bash", str(ROOT / "spawn-agent.sh"), "gx"],
        env=env, capture_output=True, text=True, timeout=90, cwd=str(ROOT))
    return r, seen


def test_spawn_trusts_the_cwd_before_tmux_new_session(box):
    r, seen = _spawn_grok(box)
    assert seen.read_text() == "trusted\n", r.stderr + r.stdout
    assert folders(box.cfg)[os.path.realpath(box.seat)]["trusted"] is True


def test_spawn_refuses_a_malformed_trust_file_before_any_pane(box):
    box.grok.mkdir()
    bad = "trusted = [\n"
    box.cfg.write_text(bad)
    before = box.cfg.read_bytes()
    r, seen = _spawn_grok(box)
    assert r.returncode == 3, r.stderr
    assert "spawn REFUSED" in r.stderr
    assert "grok_trust" in r.stderr
    assert not seen.exists()
    assert box.cfg.read_bytes() == before
