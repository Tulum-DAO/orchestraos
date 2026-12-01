"""agent-status reads is_codex_status_footer from the composer_state.py next to it, whatever is first on
sys.path (gm msg_c0acfb1f, 2026-12-01).

`scripts` is a namespace package, so `from scripts.composer_state import ...` takes the FIRST
scripts/composer_state.py on sys.path. The fleet beat runs with an older checkout first on PYTHONPATH; its
composer_state.py has no is_codex_status_footer, the ImportError killed `agent-status.py --all`, and with it
every fleet beat. Reproduced here with a stand-in older tree first on the path, in a fresh interpreter."""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

HERE = Path(__file__).resolve().parent

PROBE = textwrap.dedent("""
    import importlib.util, json, sys
    spec = importlib.util.spec_from_file_location("agent_status_probe", sys.argv[1])
    A = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(A)
    rule = "\\u2500" * 40
    screen = ["output", rule, "\\u203a fix the footer", "gpt-5.6-terra high \\u00b7 ~/orchestraos", rule]
    box = A._find_chrome(screen)
    print(json.dumps({"ghost": box and box.get("composer_ghost"), "typed": box and box.get("composer_text")}))
""")


def _run(tmp_path, old_tree_first):
    old = tmp_path / "old-tree"
    (old / "scripts").mkdir(parents=True)
    # An older composer_state: this one without the codex footer function (what the older tree carries).
    src = (HERE / "composer_state.py").read_text()
    older = src.replace("def is_codex_status_footer(", "def _not_in_the_older_tree(")
    assert older != src
    (old / "scripts" / "composer_state.py").write_text(older)
    path = [str(old), str(HERE.parent)] if old_tree_first else [str(HERE.parent)]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(path)}
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    return subprocess.run([sys.executable, str(probe), str(HERE / "agent-status.py")], cwd=str(tmp_path),
                          env=env, capture_output=True, text=True, timeout=60)


def test_an_older_tree_first_on_the_path_does_not_break_the_composer_read(tmp_path):
    r = _run(tmp_path, old_tree_first=True)
    assert r.returncode == 0, r.stderr[-2000:]
    assert "ImportError" not in r.stderr
    # the footer row is chrome, not a wrapped draft: the draft is the composer line alone
    assert '"fix the footer"' in r.stdout, r.stdout


def test_the_normal_path_reads_the_same(tmp_path):
    r = _run(tmp_path, old_tree_first=False)
    assert r.returncode == 0, r.stderr[-2000:]
    assert '"fix the footer"' in r.stdout, r.stdout
