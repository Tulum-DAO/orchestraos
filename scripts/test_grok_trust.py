"""A grok seat's directory is trusted before any pane exists.

An interactive grok process stops at "Do you trust the contents of this
directory?" unless $GROK_HOME/trusted_folders.toml (default ~/.grok) already has

    [folders."<absolute directory>"]
    trusted = true
    decided_at = <epoch seconds>

scripts/grok_trust.py prefers `grok --cwd <dir> --trust-folder inspect`, which
persists that entry and exits. It writes the file itself only when the flag
does not persist. spawn-agent.sh runs it for runtime=grok before tmux
new-session and refuses the spawn when it refuses.
"""
import json
import os
import shutil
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

# A stand-in for the grok binary. --trust-folder is boolean; the directory is --cwd;
# inspect exits after the write. persist=0 records the call and writes nothing.
_FAKE_GROK = r'''#!/usr/bin/env python3
import json, os, sys, time
log = os.environ.get("GROK_ARGV_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("\n".join(sys.argv) + "\n---\n")
if os.environ.get("GROK_FAKE_PERSIST", "1") != "1":
    sys.exit(0)
if "--trust-folder" not in sys.argv or "--cwd" not in sys.argv or "inspect" not in sys.argv:
    sys.exit(0)
cwd = os.path.realpath(sys.argv[sys.argv.index("--cwd") + 1])
home = os.environ.get("GROK_HOME") or os.path.join(os.path.expanduser("~"), ".grok")
os.makedirs(home, mode=0o700, exist_ok=True)
path = os.path.join(home, "trusted_folders.toml")
prev = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
block = "[folders." + json.dumps(cwd) + "]\ntrusted = true\ndecided_at = " + str(int(time.time())) + "\n"
if prev and not prev.endswith("\n"):
    prev += "\n"
if prev and not prev.endswith("\n\n"):
    prev += "\n"
with open(path, "w", encoding="utf-8") as fh:
    fh.write(prev + block)
os.chmod(path, 0o600)
sys.exit(0)
'''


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


def write_fake_grok(path: Path) -> Path:
    path.write_text(_FAKE_GROK)
    path.chmod(0o755)
    return path


def trust(arg, env=None, bin_path=None, persist=True):
    env = dict(env or os.environ)
    if bin_path is None:
        home = Path(env.get("HOME") or ".")
        bin_path = write_fake_grok(home / "fake-grok")
    env["GROK_FAKE_PERSIST"] = "1" if persist else "0"
    return subprocess.run(
        [sys.executable, str(TOOL), str(arg), str(bin_path)],
        capture_output=True, text=True, env=env, timeout=30)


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
    assert "--trust-folder" in r.stderr
    assert list(folders(box.cfg)) == [real]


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
    called = box.tmp / "called"
    fake = box.tmp / "destructive-grok"
    fake.write_text("#!/bin/sh\nprintf called > " + json.dumps(str(called)) + "\nexit 0\n")
    fake.chmod(0o755)
    r = trust(box.seat, bin_path=fake)
    assert r.returncode == 0, r.stderr
    assert r.stderr == ""
    assert box.cfg.read_bytes() == before
    assert os.stat(box.cfg).st_mtime_ns == mtime
    assert not called.exists()


def test_a_false_entry_becomes_trusted(box):
    """Exit 0 means the directory is trusted. trusted=false is not done."""
    box.grok.mkdir()
    real = os.path.realpath(box.seat)
    original = (
        '[folders."/keep/this"]\n'
        "trusted = true\n"
        "decided_at = 10\n"
        "\n"
        f"[folders.{json.dumps(real)}]\n"
        "trusted = false  # was asked\n"
        "decided_at = 4\n"
    )
    box.cfg.write_text(original)
    r = trust(box.seat, persist=False)
    assert r.returncode == 0, r.stderr
    data = tomllib.loads(box.cfg.read_text())
    assert data["folders"][real]["trusted"] is True
    assert data["folders"][real]["decided_at"] == 4
    assert data["folders"]["/keep/this"] == {"trusted": True, "decided_at": 10}
    assert "was asked" in box.cfg.read_text()


def test_the_flag_runs_with_stdin_closed(box):
    log = box.tmp / "stdin-kind"
    fake = box.tmp / "stdin-grok"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import os, stat, sys\n"
        "st = os.fstat(0)\n"
        "null = os.stat('/dev/null')\n"
        "kind = 'devnull' if stat.S_ISCHR(st.st_mode) and st.st_rdev == null.st_rdev else 'open'\n"
        f"open({str(log)!r}, 'w').write(kind)\n"
        "sys.exit(0)\n"
    )
    fake.chmod(0o755)
    env = os.environ.copy()
    env["HOME"] = str(box.home)
    env.pop("GROK_HOME", None)
    r = subprocess.run(
        [sys.executable, str(TOOL), str(box.seat), str(fake)],
        capture_output=True, text=True, env=env, timeout=30,
        stdin=subprocess.PIPE)
    assert r.returncode == 0, r.stderr
    assert log.read_text() == "devnull"


def test_flag_that_does_not_persist_falls_back_to_the_trust_file(box):
    r = trust(box.seat, persist=False)
    assert r.returncode == 0, r.stderr
    assert "trust file" in r.stderr
    assert "--trust-folder" not in r.stderr
    real = os.path.realpath(box.seat)
    entry = folders(box.cfg)[real]
    assert entry["trusted"] is True
    assert abs(entry["decided_at"] - int(time.time())) <= 5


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
    called = box.tmp / "called"
    fake = box.tmp / "destructive-grok"
    fake.write_text("#!/bin/sh\nprintf called > " + json.dumps(str(called)) + "\nexit 0\n")
    fake.chmod(0o755)
    r = trust(box.seat, bin_path=fake)
    assert r.returncode == 3, r.stderr
    assert "refused" in r.stderr
    assert box.cfg.read_bytes() == before
    assert not called.exists()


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
        GROK_ARGV_LOG=str(box.tmp / "grok-argv.log"),
        GROK_FAKE_PERSIST="1",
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
    write_fake_grok(binn / "grok")
    env = _spawn_env(box, binn)
    r = subprocess.run(
        ["bash", str(ROOT / "spawn-agent.sh"), "gx"],
        env=env, capture_output=True, text=True, timeout=90, cwd=str(ROOT))
    return r, seen


def test_spawn_trusts_the_cwd_before_tmux_new_session(box):
    r, seen = _spawn_grok(box)
    assert seen.read_text() == "trusted\n", r.stderr + r.stdout
    real = os.path.realpath(box.seat)
    assert list(folders(box.cfg)) == [real]
    assert folders(box.cfg)[real]["trusted"] is True
    argv = (box.tmp / "grok-argv.log").read_text()
    assert "--trust-folder" in argv and "--cwd" in argv and "inspect" in argv
    assert "--trust-folder" in r.stdout + r.stderr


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
    assert not (box.tmp / "grok-argv.log").exists()


def test_real_binary_fresh_cwd_boots_without_a_trust_prompt(tmp_path):
    """Lab tmux, the real grok binary, an empty trust store.

    The flag persists exactly the fresh directory. The interactive screen is the
    composer, not the directory-trust question. Skips when grok is not installed
    or this home has no sign-in, because a login wall is not the trust question.
    """
    grok = shutil.which("grok")
    if not grok:
        pytest.skip("grok is not installed")
    live = Path.home() / ".grok" / "auth.json"
    ghome = tmp_path / "ghome"
    seat = tmp_path / "seat"
    seat.mkdir()
    ghome.mkdir()
    if live.is_file():
        shutil.copy(live, ghome / "auth.json")
        os.chmod(ghome / "auth.json", 0o600)
    env = os.environ.copy()
    env["GROK_HOME"] = str(ghome)
    env["GROK_CLAUDE_HOOKS_ENABLED"] = "false"
    env["GROK_CURSOR_HOOKS_ENABLED"] = "false"
    env["GROK_CLAUDE_MCPS_ENABLED"] = "false"
    env["GROK_CURSOR_MCPS_ENABLED"] = "false"
    env.pop("TMUX", None)
    pre = subprocess.run(
        [sys.executable, str(TOOL), str(seat), grok],
        capture_output=True, text=True, env=env, timeout=40)
    assert pre.returncode == 0, pre.stderr
    assert "--trust-folder" in pre.stderr
    assert list(folders(ghome / "trusted_folders.toml")) == [os.path.realpath(seat)]

    sock = tmp_path / "sock"
    subprocess.run(
        ["tmux", "-S", str(sock), "new-session", "-d", "-s", "lab",
         "-c", str(seat), "-x", "100", "-y", "30"],
        check=True, env=env, timeout=15)
    cmd = (
        "env GROK_HOME=" + json.dumps(str(ghome))
        + " GROK_CLAUDE_HOOKS_ENABLED=false GROK_CURSOR_HOOKS_ENABLED=false "
        + json.dumps(grok) + " --minimal --no-alt-screen"
    )
    try:
        subprocess.run(
            ["tmux", "-S", str(sock), "send-keys", "-t", "lab", cmd, "Enter"],
            check=True, timeout=15)
        pane = ""
        for _ in range(20):
            time.sleep(1)
            pane = subprocess.run(
                ["tmux", "-S", str(sock), "capture-pane", "-t", "lab", "-p"],
                capture_output=True, text=True, timeout=15).stdout
            if "Do you trust the contents of this directory?" in pane:
                raise AssertionError("a fresh directory still showed the trust prompt")
            if "Approve in your browser" in pane or "Not signed in" in pane:
                pytest.skip("grok is not signed in; the trust store already has the directory")
            if "Grok Build" in pane:
                break
        else:
            raise AssertionError("the grok screen did not come up")
        assert "Do you trust the contents of this directory?" not in pane
    finally:
        subprocess.run(
            ["tmux", "-S", str(sock), "kill-session", "-t", "lab"],
            capture_output=True, timeout=15)
