"""composer_state imports under BOTH ways the fleet loads it (gm msg_e0eb2a52, 12-11).

boot_inject.py runs as a SCRIPT (`python3 ~/.orchestra/scripts/boot_inject.py`): only its own
directory is on sys.path, so `from scripts.runtime_signatures import ...` raised
ModuleNotFoundError: No module named 'scripts' and pm-glenn booted bootstrap_failed.
Package importers (agent-status.py, watch_gateway.py: `from scripts.composer_state import ...`
with ~/.orchestra on the path) must keep working unchanged.
"""
import os
import subprocess
import sys

import pytest

SCRIPTS = os.environ.get("COMPOSER_STATE_DIR", os.path.dirname(os.path.abspath(__file__)))


def _run(code, cwd, path0):
    # -I: no PYTHONPATH, no user site, cwd NOT on sys.path (the shape of `python3 /path/x.py`)
    r = subprocess.run([sys.executable, "-I", "-c",
                        f"import sys; sys.path.insert(0, {path0!r}); {code}; print('IMPORT_OK')"],
                       cwd=cwd, capture_output=True, text=True, timeout=30)
    return r.returncode, r.stdout + r.stderr


@pytest.mark.skipif(not os.path.isfile(os.path.join(SCRIPTS, "composer_state.py")),
                    reason="no composer_state.py at COMPOSER_STATE_DIR")
@pytest.mark.parametrize("cwd", ["/tmp", os.path.expanduser("~")])
def test_script_mode_sibling_import(cwd):
    rc, out = _run("from composer_state import classify_input_line", cwd, SCRIPTS)
    assert rc == 0 and "IMPORT_OK" in out, out


@pytest.mark.skipif(not os.path.isfile(os.path.join(SCRIPTS, "composer_state.py")),
                    reason="no composer_state.py at COMPOSER_STATE_DIR")
def test_package_mode_import_unchanged():
    rc, out = _run("from scripts.composer_state import classify_input_line",
                   "/tmp", os.path.dirname(SCRIPTS))
    assert rc == 0 and "IMPORT_OK" in out, out
