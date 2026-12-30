"""Ack-continue: a final reply ending with the marker is answered "continue", capped per session BELOW Claude Code's own
Stop-hook block cap (CLAUDE_CODE_STOP_HOOK_BLOCK_CAP, default 8), with room for the digest's block, so the hook's cap
is what ends a loop and it is logged; a reply without the marker resets the count."""
import importlib.util
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "agent-queue-drain.py"
CLI_DEFAULT_BLOCK_CAP = 8


def _load():
    spec = importlib.util.spec_from_file_location("aqd_ack_cap", HOOK)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _stop(m, tmp_path, text, sid="s1"):
    return m.ack_continue({"session_id": sid, "last_assistant_message": text, "stop_hook_active": True},
                          str(tmp_path / "state"), "t")


def test_the_cap_ends_a_marker_loop_before_the_cli_does(tmp_path, monkeypatch):
    monkeypatch.setenv("AQD_ACK_LOG", str(tmp_path / "ack.log"))
    m = _load()
    assert m.ACK_CONTINUE_CAP + 1 < CLI_DEFAULT_BLOCK_CAP, "room for the digest's block under the CLI's cap"
    reply = "On it.\n" + m.ACK_MARKER
    blocks = 0
    while _stop(m, tmp_path, reply) == {"decision": "block", "reason": "continue"}:
        blocks += 1
        assert blocks <= m.ACK_CONTINUE_CAP
    assert blocks == m.ACK_CONTINUE_CAP
    log = (tmp_path / "ack.log").read_text()
    assert len(log.strip().splitlines()) == m.ACK_CONTINUE_CAP + 1      # one line per continue, one for the cap


def test_a_reply_without_the_marker_is_not_blocked_and_resets_the_count(tmp_path, monkeypatch):
    monkeypatch.setenv("AQD_ACK_LOG", str(tmp_path / "ack.log"))
    m = _load()
    reply = "On it.\n" + m.ACK_MARKER
    for _ in range(m.ACK_CONTINUE_CAP - 1):
        assert _stop(m, tmp_path, reply)
    assert _stop(m, tmp_path, "Done: the answer.") is None
    assert _stop(m, tmp_path, reply) == {"decision": "block", "reason": "continue"}   # counting from zero again
    assert _stop(m, tmp_path, "The marker mid-reply " + m.ACK_MARKER + " is not the last line.") is None
