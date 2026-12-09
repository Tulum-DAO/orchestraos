"""react_hint (hooks/react_hint.py) and its state-event-hook wiring: a seat that reacted is told once, at its next tool
boundary, as the PostToolUse hook's additionalContext; nothing on other events, stale reactions or a second call."""
import io
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import react_hint as RH  # noqa: E402


def _write(d, sid="sess-1", ref="sess-1~u1#0", emoji="😎", at=None):
    base = os.path.join(d, "state", "react-decider", "last")
    os.makedirs(base, exist_ok=True)
    at = at if at is not None else time.time()
    with open(os.path.join(base, sid + ".json"), "w", encoding="utf-8") as fh:
        json.dump({"agent": "gm", "ref": ref, "emoji": emoji,
                   "at": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + ".000Z"}, fh)


def test_told_once_per_reaction(tmp_path):
    _write(str(tmp_path))
    line = RH.run(str(tmp_path), "sess-1")
    assert line and "😎" in line and "Do not repeat" in line
    assert RH.run(str(tmp_path), "sess-1") is None          # once
    _write(str(tmp_path), emoji="✅")                         # the turn-end swap is news again
    assert "✅" in RH.run(str(tmp_path), "sess-1")


def test_nothing_without_a_fresh_reaction(tmp_path):
    assert RH.run(str(tmp_path), "sess-1") is None
    _write(str(tmp_path), at=time.time() - RH.FRESH_S - 5)
    assert RH.run(str(tmp_path), "sess-1") is None
    assert RH.run(str(tmp_path), "") is None
    assert RH.run(str(tmp_path), "../etc") is None


def test_state_hook_prints_it_only_on_post_tool_use(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("seh", os.path.join(os.path.dirname(HERE), "state-event-hook.py"))
    seh = importlib.util.module_from_spec(spec)
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    spec.loader.exec_module(seh)
    _write(str(tmp_path))
    out = io.StringIO()
    seh.react_hint({"session_id": "sess-1"}, out=out)
    got = json.loads(out.getvalue())
    assert got["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "😎" in got["hookSpecificOutput"]["additionalContext"]
    out2 = io.StringIO()
    seh.react_hint({"session_id": "sess-1"}, out=out2)
    assert out2.getvalue() == ""                               # once
    src = open(os.path.join(os.path.dirname(HERE), "state-event-hook.py"), encoding="utf-8").read()
    assert 'if event == "PostToolUse":\n        react_hint(data)' in src
