"""netlify_url_guard refuses `netlify deploy --alias/--branch` (it publishes a "--" URL) and nothing else."""
import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
GUARD = os.environ.get("NETLIFY_GUARD_UNDER_TEST") or os.path.join(HERE, "netlify_url_guard.py")


def run(cmd, tmp_path, tool="Bash"):
    env = dict(os.environ, NETLIFY_URL_GUARD_LOG=str(tmp_path / "g.log"))
    r = subprocess.run([sys.executable, GUARD], input=json.dumps({"tool_name": tool, "tool_input": {"command": cmd}}),
                       capture_output=True, text=True, env=env, timeout=20)
    return r.returncode, r.stderr, (tmp_path / "g.log").read_text() if (tmp_path / "g.log").exists() else ""


@pytest.mark.parametrize("cmd", [
    "netlify deploy --alias api-docs --dir dist",
    "netlify deploy --dir=dist --alias=preview-1",
    "cd site && npx netlify deploy --branch staging --dir dist",
    "npx netlify-cli deploy --branch=staging",
    "ntl deploy -b staging --dir dist",
    "/home/shaw/node_modules/.bin/netlify deploy --prod --alias x --dir .",
    "npm run build; netlify deploy --alias x",
    "nice -n 19 taskset -c 6,7 timeout 600 npx netlify deploy --alias x",
    "true || netlify deploy --alias x",
    "cat > b.txt <<'EOF'\nhello\nEOF\nnetlify deploy --alias x --dir .",
])
def test_alias_and_branch_deploys_are_refused(cmd, tmp_path):
    rc, err, log = run(cmd, tmp_path)
    assert rc == 2, (cmd, err)
    assert "double hyphen" in err and "pages site" in err
    assert "REFUSE" in log and cmd not in log           # sha only, never the command text


@pytest.mark.parametrize("cmd", [
    "netlify deploy --prod --dir dist",
    "netlify deploy --dir dist",                               # draft preview for the seat itself
    "netlify sites:create --name acme-pages",
    "git commit -m 'never use netlify deploy --alias again'",
    "echo \"netlify deploy --alias x\" >> notes.md",
    "grep -rn -- '--alias' docs/",
    "netlify env:list --context branch-deploy",
    "python3 msg_store.py send --body-file b.txt --subject 'netlify deploy --branch is banned'",
    "echo netlify deploy --alias x",
    "git commit -m \"rule:\nnetlify deploy --alias is banned\"",
    # a first version refused this: a report quoting the rule inside a heredoc body
    "cat > b.txt <<'EOF'\n- Refuses netlify|ntl|netlify-cli deploy carrying --alias, --branch or -b.\nEOF\npython3 msg_store.py send --body-file b.txt",
    "cat <<-EOF > b.txt\n\tnetlify deploy --branch x\n\tEOF\nls",
])
def test_other_commands_pass(cmd, tmp_path):
    rc, err, _ = run(cmd, tmp_path)
    assert rc == 0, (cmd, err)


def _raw(payload, tmp_path):
    env = dict(os.environ, NETLIFY_URL_GUARD_LOG=str(tmp_path / "g.log"))
    return subprocess.run([sys.executable, GUARD], input=json.dumps(payload), capture_output=True, text=True,
                          env=env, timeout=20).returncode


@pytest.mark.parametrize("payload", [
    {"tool_name": "shell", "tool_input": {"command": ["bash", "-lc", "netlify deploy --alias x"]}},   # codex argv list
    {"tool_name": "exec_command", "tool_input": {"command": "npx netlify deploy --branch x"}},
    {"hook_event_name": "PreToolUse", "command": "netlify deploy --alias x"},                      # top-level command
    {"tool_name": "run_terminal_cmd", "tool_input": {"command": "ntl deploy -b x"}},               # grok-style name
])
def test_other_runtimes_shell_shapes_are_refused(payload, tmp_path):
    assert _raw(payload, tmp_path) == 2


def test_other_runtimes_safe_shapes_pass(tmp_path):
    assert _raw({"tool_name": "shell", "tool_input": {"command": ["bash", "-lc", "netlify deploy --prod"]}}, tmp_path) == 0
    assert _raw({"tool_name": "Edit", "tool_input": {"command": "netlify deploy --alias x"}}, tmp_path) == 0


def test_non_bash_tools_and_garbage_fail_open(tmp_path):
    assert run("netlify deploy --alias x", tmp_path, tool="Write")[0] == 0
    r = subprocess.run([sys.executable, GUARD], input="not json", capture_output=True, text=True, timeout=20)
    assert r.returncode == 0
