"""The chip-dodge threshold is the CLI's MEASURED paste-chip onset (gm msg_8a9f8d1e, 2026-11-28).

Measured on Claude Code 2.1.284 by typing with `send-keys -l` into a fresh composer (nothing submitted):
780 chars stay inline and 820 chip at pane widths 80, 212 and 300; newlines never chip on their own
(300 chars over 5 lines and 780 chars over 8 lines stay inline). Below the onset a message is typed whole,
so the seat answers it without a Read of /tmp/agent-inject-*.md first.
"""
import importlib.util
import os

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("wg_chip", os.path.join(_ROOT, "scripts", "watch_gateway.py"))
wg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wg)


def _words(n):
    return ("word " * (n // 5 + 1))[:n]


@pytest.mark.parametrize("text", [
    _words(780),                                                   # one line at the inline ceiling
    "\n".join([_words(60)] * 5),                                   # a short message over several lines
    "\n".join([_words(90)] * 8),                                   # 8 lines, still under the onset
])
def test_under_the_measured_onset_is_typed_whole(tmp_path, text):
    sent, ptr = wg.chipsafe_text(text, tmp_dir=str(tmp_path), runtime="claude")
    assert (sent, ptr) == (text, None)
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("text", [
    _words(781),
    "😀" * 400,             # 400 code points, 800 UTF-16 units: the CLI is Node and counts units
])
def test_over_the_onset_still_dodges(tmp_path, text):
    sent, ptr = wg.chipsafe_text(text, tmp_dir=str(tmp_path), runtime="claude")
    assert ptr and sent.startswith("[LONG-MSG chip-dodge] ")
    with open(ptr) as fh:
        assert fh.read() == text


@pytest.mark.parametrize("runtime", [None, "codex", "gemini", "grok"])
def test_an_unmeasured_runtime_keeps_the_conservative_rule(tmp_path, runtime):
    """Only Claude Code's onset was measured: a codex/gemini/grok pane (or an unknown one) still dodges a
    700-char line and a short 3-newline message."""
    for text in (_words(700), "\n".join([_words(20)] * 4)):
        sent, ptr = wg.chipsafe_text(text, tmp_dir=str(tmp_path), runtime=runtime)
        assert ptr and sent.startswith("[LONG-MSG chip-dodge] ")


# ---------------- the call site: verified_inject passes the pane's runtime (test the call site, not the helper)
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_gateway as G  # noqa: E402  (the module verified_inject lives in)


class _Det:
    def __init__(self, runtime): self._rt = runtime
    def get_agent_status(self, sess):
        return {"state": "idle", "activity": "", "process": {"runtime": self._rt}}


class _Tmux:
    def __init__(self): self.calls = []
    def __call__(self, *args, timeout=5):
        self.calls.append(args)
        return types.SimpleNamespace(returncode=0, stdout="some output\n❯ \n" if args[0] == "capture-pane" else "")


@pytest.mark.parametrize("runtime,inline", [("claude", True), ("codex", False)])
def test_verified_inject_types_a_short_multiline_message_whole_on_claude_only(monkeypatch, tmp_path, runtime, inline):
    t = _Tmux()
    monkeypatch.setattr(G, "_tmux", t)
    monkeypatch.setattr(G, "INJECT_INGEST_WAIT_S", 0.0)
    monkeypatch.setattr(G, "CHIP_DODGE_TMP_DIR", str(tmp_path))
    monkeypatch.setenv("WATCH_GATEWAY_INJECT_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setattr(G, "_agent_status", lambda: _Det(runtime))
    import time as _t
    monkeypatch.setattr(_t, "sleep", lambda s: None)
    text = "Explain this in the simplest way possible:\n" + "\n".join([_words(80)] * 6)
    G.verified_inject("tgt", text)
    typed = [c[-1] for c in t.calls if c[0] == "send-keys" and "-l" in c]
    assert typed, t.calls
    assert (typed[0] == text) is inline
    assert typed[0].startswith("[LONG-MSG chip-dodge] ") is (not inline)
