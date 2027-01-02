"""The router's msg_store CLI path (gm msg_ccce6b41, 12-03). Send-time delivery and the down-page run this file
inside the SENDER's process, and an overlay cron exports ORCHESTRA_ROOT=<overlay>, a tree with no msg_store.py.
CODE_ROOT/msg_store.py then named a missing file: every down-page agent hop exited 2, and every injected "To reply:"
line told the reader to run a file that does not exist. Each check runs in a fresh interpreter, since CODE_ROOT is
read at import."""
import json
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

_PROBE = r"""
import importlib.util, json, subprocess, sys, types
s = importlib.util.spec_from_file_location("mr", sys.argv[1]); mr = importlib.util.module_from_spec(s)
s.loader.exec_module(mr)
runs = []
mr.subprocess.run = lambda argv, **k: runs.append(argv) or types.SimpleNamespace(returncode=0, stderr="")
mr._send_page("gm", "[DOWN] a", "body")
class Store:
    def has_superseding_row(self, *a): return False
line = mr.format_injection({"id": "msg_probe_path", "from_agent": "pm", "to_agent": "gm", "type": "reply",
    "subject": "hi", "body": "x", "priority": "high", "created_at": "2099-01-01T00:00:00+00:00",
    "metadata": None, "parent_id": None}, Store())
print(json.dumps({"page_cli": runs[0][1], "line": line}))
"""


def _probe(tmp_path, code_root):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "ORCH_DIR")}
    env.update(ORCHESTRA_DIR=str(data), ORCHESTRA_ROOT=str(code_root))
    r = subprocess.run([sys.executable, "-c", _PROBE, str(ROOT / "scripts" / "message-router.py")], cwd=str(tmp_path),
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-1500:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_a_root_without_msg_store_falls_back_to_this_checkouts_store(tmp_path):
    overlay = tmp_path / "overlay"          # the overlay's shape: a code root with no msg_store.py
    overlay.mkdir()
    out = _probe(tmp_path, overlay)
    assert out["page_cli"] == str(ROOT / "msg_store.py") and pathlib.Path(out["page_cli"]).is_file()
    assert f"To reply: python3 {ROOT / 'msg_store.py'} reply --message-id " in out["line"]
    assert str(overlay) not in out["line"]


def test_a_root_that_has_its_own_msg_store_keeps_it(tmp_path):
    own = tmp_path / "install"
    own.mkdir()
    (own / "msg_store.py").write_text((ROOT / "msg_store.py").read_text())   # an install's own copy
    out = _probe(tmp_path, own)
    assert out["page_cli"] == str(own / "msg_store.py")
    assert f"To reply: python3 {own / 'msg_store.py'} reply --message-id " in out["line"]
