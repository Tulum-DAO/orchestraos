"""run.sh turns the context views on by default, before it starts the relay, and an explicit 0 still turns them off."""
import os
import re
import subprocess

RUN_SH = os.path.join(os.path.dirname(__file__), "run.sh")


def _lines():
    with open(RUN_SH) as f:
        return f.read().splitlines()


def _export_line():
    hits = [i for i, l in enumerate(_lines()) if re.match(r"\s*export ARTURO_CONTEXT_FILES=", l)]
    assert len(hits) == 1, "run.sh must set ARTURO_CONTEXT_FILES exactly once"
    return hits[0]


def _value(env):
    line = _lines()[_export_line()]
    out = subprocess.run(["bash", "-c", line + '\nprintf %s "$ARTURO_CONTEXT_FILES"'],
                         env=env, capture_output=True, text=True, check=True)
    return out.stdout


def test_default_is_on():
    assert _value({"PATH": os.environ.get("PATH", "")}) == "1"


def test_explicit_zero_wins():
    assert _value({"PATH": os.environ.get("PATH", ""), "ARTURO_CONTEXT_FILES": "0"}) == "0"


def test_set_before_the_relay_starts():
    exec_at = next(i for i, l in enumerate(_lines()) if l.startswith("exec python3 services/arturo/arturo-proxy.py"))
    assert _export_line() < exec_at
