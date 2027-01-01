"""run.sh turns live partial transcripts on by default (the engine is windowed and budget-capped), and an explicit 0
still turns them off. The relay reads the flag from its environment only: .env.secrets is never sourced into it."""
import os
import re
import subprocess

RUN_SH = os.path.join(os.path.dirname(__file__), "run.sh")


def _lines():
    with open(RUN_SH) as f:
        return f.read().splitlines()


def _export_line():
    hits = [i for i, l in enumerate(_lines()) if re.match(r"\s*export ARTURO_STREAM_PARTIALS=", l)]
    assert len(hits) == 1, "run.sh must set ARTURO_STREAM_PARTIALS exactly once"
    return hits[0]


def _value(env):
    line = _lines()[_export_line()]
    out = subprocess.run(["bash", "-c", line + '\nprintf %s "$ARTURO_STREAM_PARTIALS"'],
                         env=env, capture_output=True, text=True, check=True)
    return out.stdout


def test_default_is_on():
    assert _value({"PATH": os.environ.get("PATH", "")}) == "1"


def test_explicit_zero_wins():
    assert _value({"PATH": os.environ.get("PATH", ""), "ARTURO_STREAM_PARTIALS": "0"}) == "0"


def test_set_before_the_relay_starts():
    exec_at = next(i for i, l in enumerate(_lines()) if l.startswith("exec python3 services/arturo/arturo-proxy.py"))
    assert _export_line() < exec_at


def test_the_engine_it_turns_on_is_windowed_and_capped():
    from services.arturo import ptt_stream
    engine = ptt_stream.PartialsEngine(scribe_fn=lambda *a, **k: "", emit_fn=lambda e: None)
    assert engine.window_bytes <= 12.0 * engine.bytes_per_s
    assert engine.budget_s <= 300.0
