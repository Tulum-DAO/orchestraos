"""RED-first: every agent CLI the proxy starts runs with CLAUDE_CODE_DISABLE_AUTO_MEMORY=1, and its environment
gains nothing else.

Started from the service's working directory, the claude CLI sends that directory's auto-memory index with every
prompt (`--setting-sources ""` does not stop it). Those are the developers' notes, not Arturo's, and they change
whenever one is saved. One test per spawn path: the cold brain, the streamed text turn, the warm pools (text and
voice), the helpers and the analyst. Nothing spawns a real CLI.
"""
import importlib.util
import io
import os
import pathlib

import pytest

from services.arturo import brain, dispatcher, helpers
from services.arturo.cli_events import stream_command

OFF = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
SESSION = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")


@pytest.fixture
def parent_env(monkeypatch):
    """A parent environment with the session markers the CLIs must not inherit, and one ordinary variable."""
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("ARTURO_TEST_PASSTHROUGH", "kept")
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", raising=False)


def changes(env, unset=SESSION):
    """How `env` differs from this process's environment minus `unset`, by KEY only (a failure never prints a
    value: the parent environment can hold secrets). The invariant is exactly {"+CLAUDE_CODE_DISABLE_AUTO_MEMORY"}."""
    base = {k: v for k, v in os.environ.items() if k not in unset}
    env = env or {}
    out = {f"+{k}" for k in env.keys() - base.keys()} | {f"-{k}" for k in base.keys() - env.keys()}
    out |= {f"~{k}" for k in env.keys() & base.keys() if env[k] != base[k]}
    assert env.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY") == "1", sorted(out)
    return out


class _Proc:
    def __init__(self, lines=()):
        self.stdin = io.StringIO()
        self.stdout = iter(lines)
        self.returncode = 0

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


def test_the_cold_brain_runs_without_auto_memory(monkeypatch, parent_env):
    seen = {}

    def run(argv, **kw):
        seen.update(kw)
        return type("R", (), {"returncode": 0, "stdout": "Fine.", "stderr": ""})()
    monkeypatch.setattr(brain.subprocess, "run", run)
    assert brain.run_command(brain.runtime_command("claude", "claude", "sys", "hi"), 5) == "Fine."
    assert changes(seen["env"]) == {"+CLAUDE_CODE_DISABLE_AUTO_MEMORY"}


def _proxy(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTURO_VOICE_CALLS_DIR", str(tmp_path / "vc"))
    spec = importlib.util.spec_from_file_location("arturo_proxy_no_auto_memory",
                                                  pathlib.Path("services/arturo/arturo-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_streamed_text_turn_runs_without_auto_memory(monkeypatch, tmp_path, parent_env):
    mod = _proxy(monkeypatch, tmp_path)
    seen = {}
    monkeypatch.setattr(mod.subprocess, "Popen", lambda argv, **kw: seen.update(kw) or _Proc(["a\n"]))
    assert list(mod._spawn_stream(stream_command("claude", "claude", "sys", "hi"))) == ["a\n"]
    assert changes(seen["env"]) == {"+CLAUDE_CODE_DISABLE_AUTO_MEMORY"}


def test_the_warm_pools_run_without_auto_memory(monkeypatch, tmp_path, parent_env):
    mod = _proxy(monkeypatch, tmp_path)
    seen = []
    monkeypatch.setattr(mod.subprocess, "Popen", lambda argv, **kw: seen.append((argv, kw["env"])) or _Proc())
    mod._spawn_warm(["claude", "-p"], env={"A": "1"})               # the text pool: the turn's env, plus the switch
    mod._spawn_warm(["claude", "-p"])                                 # no env given: the parent's, plus the switch
    mod._spawn_voice_warm(["claude", "-p"], env={"A": "1"})         # the voice pool goes through _spawn_warm
    assert seen[0][1] == {"A": "1", **OFF} and seen[2][1] == {"A": "1", **OFF}
    assert changes(seen[1][1], unset=()) == {"+CLAUDE_CODE_DISABLE_AUTO_MEMORY"}
    assert seen[2][0][:3] == ["nice", "-n", "5"]


def test_a_helper_runs_without_auto_memory(monkeypatch, tmp_path, parent_env):
    seen = {}

    def popen(argv, **kw):
        seen.update(kw)
        return _Proc(['{"type": "result", "is_error": false, "result": "done"}\n'])
    assert helpers.HelperRun(["claude", "-p"], "look", 5, cwd=str(tmp_path), popen=popen).run() == ("done", True)
    assert changes(seen["env"]) == {"+CLAUDE_CODE_DISABLE_AUTO_MEMORY"}


def test_the_analyst_runs_without_auto_memory(monkeypatch, parent_env):
    seen = {}

    def popen(argv, **kw):
        seen.update(kw)
        raise OSError("stop here")                                     # spawn "fails": the analyst degrades
    monkeypatch.setattr(dispatcher.subprocess, "Popen", popen)
    assert dispatcher.run_analyst("q", cmd=["claude", "-p"], mem_floor_mb=0, hydration="h") == (False, "")
    assert changes(seen["env"], unset=()) == {"+CLAUDE_CODE_DISABLE_AUTO_MEMORY"}     # it inherits the rest whole
