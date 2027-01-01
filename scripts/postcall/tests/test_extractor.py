"""The real cmt-v2 extractor (design §2): argv shape, failure vs. empty, output parsing, shape
validation. Every test injects a fake `runner`; the real `claude` CLI is never invoked."""
import os
import json
import subprocess
from types import SimpleNamespace

import pytest

from postcall import extractor, sources


def _call(transcript="**SPEAKER_00** _[00:01]_\nHi, I'm Shaw. I will email you the deck tomorrow.\n"):
    return sources.Call(call_id="pocket:t1", source="pocket", title="t", created_at="2026-11-25T10:00:00Z",
                        duration_s=600, category="call", diarized=True, ingested=True,
                        transcript=transcript, content_hash="h")


def _item(**over):
    item = {"owner": "shaw", "kind": "commitment", "counterpart": "Ana", "project": "",
            "action_type": "email", "operation": "send", "deliverable": "deck",
            "commitment_text": "email Ana the deck", "timeframe": "tomorrow", "explicit_date": "",
            "quote": "I will email you the deck tomorrow.", "speaker": "SPEAKER_00",
            "agent_takeable": True, "agent_work": "draft the email", "recurring": False}
    item.update(over)
    return item


def _payload(items):
    return {"shaw_label": "SPEAKER_00", "shaw_label_evidence": "Hi, I'm Shaw.", "items": items}


class FakeRunner:
    """Records each call and returns a canned CompletedProcess-like result (or raises)."""

    def __init__(self, stdout="", returncode=0, stderr="", raises=None):
        self.stdout, self.returncode, self.stderr, self.raises = stdout, returncode, stderr, raises
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        if self.raises is not None:
            raise self.raises
        return SimpleNamespace(stdout=self.stdout, stderr=self.stderr, returncode=self.returncode)


def _ok_runner(items=None):
    return FakeRunner(stdout=json.dumps(_payload([_item()] if items is None else items)))


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("POSTCALL_CLAUDE_BIN", raising=False)
    monkeypatch.delenv("POSTCALL_EXTRACT_MODEL", raising=False)


# --- argv / invocation -------------------------------------------------------------------------

# Spelled out, not read from the module, so a weakened constant turns these tests red (#1046).
NO_TOOLS = ["--tools", "", "--strict-mcp-config", "--setting-sources", "local"]

def test_argv_is_niced_pinned_headless_and_carries_prompt_and_transcript():
    runner = _ok_runner()
    call = _call()
    extractor.run(call, runner=runner)
    argv, kw = runner.calls[0]
    assert argv[:11] == ["env", "-u", "TMUX", "-u", "TMUX_PANE", "nice", "-n", "19", "taskset", "-c", "6,7"]
    assert argv[11] == "claude" and argv[12:] == NO_TOOLS + ["-p"]
    prompt = kw["input"]
    assert call.transcript in prompt
    assert extractor.PROMPT_VERSION == "cmt-v3"
    assert extractor.PROMPT_VERSION in prompt
    assert "owner" in prompt and "participant" in prompt and "verbatim" in prompt.lower()


def test_prompt_states_shaw_is_always_a_speaker():
    """Shaw's standing fact (gm msg_f044ef4d): Shaw is one of the diarized speakers in every
    recording; the extractor picks WHICH label is Shaw, never WHETHER he is present."""
    prompt = extractor.build_prompt("x")[0]
    assert "Shaw is one of the diarized speakers in EVERY recording" in prompt
    assert "never decide that Shaw is absent" in prompt
    assert "leave shaw_label_evidence empty" in prompt          # an unproven guess fails closed in ground()


def test_claude_bin_from_param_or_env(monkeypatch):
    runner = _ok_runner()
    extractor.run(_call(), runner=runner, claude_bin="/opt/claude")
    assert runner.calls[0][0][11] == "/opt/claude"
    monkeypatch.setenv("POSTCALL_CLAUDE_BIN", "/env/claude")
    extractor.run(_call(), runner=runner)
    assert runner.calls[1][0][11] == "/env/claude"


def test_model_flag_absent_by_default():
    runner = _ok_runner()
    extractor.run(_call(), runner=runner)
    assert "--model" not in runner.calls[0][0]
    assert len(runner.calls[0][0]) == 18  # prefix(11) + bin + no-tools(5) + -p; the prompt goes on stdin


def test_model_flag_from_param_or_env(monkeypatch):
    runner = _ok_runner()
    extractor.run(_call(), runner=runner, model="sonnet")
    argv = runner.calls[0][0]
    assert argv[18:20] == ["--model", "sonnet"]
    monkeypatch.setenv("POSTCALL_EXTRACT_MODEL", "opus")
    extractor.run(_call(), runner=runner)
    assert runner.calls[1][0][18:20] == ["--model", "opus"]


def test_the_prompt_goes_on_stdin_never_in_argv():
    # argv is world-readable (ps, /proc/<pid>/cmdline, the fleet's proc snapshot on disk): no call
    # transcript text or prompt text may ride in it.
    runner = _ok_runner()
    call = _call("**SPEAKER_00** _[00:01]_\nHi, I'm Shaw. The private number is 4417 and the deck is late.\n")
    extractor.run(call, runner=runner, model="sonnet")
    argv, kw = runner.calls[0]
    assert "4417" in kw["input"] and extractor.PROMPT_VERSION in kw["input"]
    assert not any("4417" in a or "deck" in a or extractor.PROMPT_VERSION in a for a in argv)
    assert all(len(a) < 100 for a in argv)


def test_input_capture_and_timeout_passed():
    runner = _ok_runner()
    extractor.run(_call(), runner=runner, timeout=42)
    _, kw = runner.calls[0]
    assert "stdin" not in kw and isinstance(kw["input"], str)
    assert kw["timeout"] == 42
    assert kw["capture_output"] is True and kw["text"] is True


# --- parsing -------------------------------------------------------------------------------------

def test_valid_json_is_ok_with_items():
    ex = extractor.run(_call(), runner=_ok_runner())
    assert ex.ok is True and ex.error is None
    assert ex.raw["shaw_label"] == "SPEAKER_00"
    assert ex.raw["items"] == [_item()]


def test_code_fenced_json_is_parsed():
    body = json.dumps(_payload([_item()]))
    ex = extractor.run(_call(), runner=FakeRunner(stdout=f"```json\n{body}\n```\n"))
    assert ex.ok is True and len(ex.raw["items"]) == 1


def test_fenced_block_wins_over_stray_braces_in_prose():
    body = json.dumps(_payload([_item()]))
    out = f"I skipped {{the pleasantries}} as asked.\n```json\n{body}\n```\n"
    ex = extractor.run(_call(), runner=FakeRunner(stdout=out))
    assert ex.ok is True and len(ex.raw["items"]) == 1


def test_leading_and_trailing_prose_around_json_is_parsed():
    body = json.dumps(_payload([_item(quote="a {brace} inside a string")]))
    ex = extractor.run(_call(), runner=FakeRunner(stdout=f"Here you go:\n{body}\nHope that helps {{}}"))
    assert ex.ok is True
    assert ex.raw["items"][0]["quote"] == "a {brace} inside a string"


def test_empty_items_is_ok_not_failure():
    ex = extractor.run(_call(), runner=_ok_runner(items=[]))
    assert ex.ok is True and ex.error is None
    assert ex.raw["items"] == []


def test_bad_json_is_failure():
    ex = extractor.run(_call(), runner=FakeRunner(stdout='{"items": [ oops'))
    assert ex.ok is False and ex.raw is None and ex.error == "bad json"


def test_no_json_object_at_all_is_failure():
    ex = extractor.run(_call(), runner=FakeRunner(stdout="I could not find anything."))
    assert ex.ok is False and ex.error == "bad json"


def test_wrong_shape_is_failure():
    ex = extractor.run(_call(), runner=FakeRunner(stdout='{"commitments": []}'))
    assert ex.ok is False and ex.raw is None


# --- process failures ------------------------------------------------------------------------------

def test_nonzero_returncode_is_failure():
    ex = extractor.run(_call(), runner=FakeRunner(stdout=json.dumps(_payload([])), returncode=3,
                                                  stderr="boom"))
    assert ex.ok is False and ex.raw is None
    assert "3" in ex.error


def test_timeout_is_failure():
    runner = FakeRunner(raises=subprocess.TimeoutExpired(cmd="claude", timeout=180))
    ex = extractor.run(_call(), runner=runner)
    assert ex.ok is False and ex.raw is None and ex.error == "timeout"


def test_oserror_is_failure():
    ex = extractor.run(_call(), runner=FakeRunner(raises=FileNotFoundError("no claude")))
    assert ex.ok is False and ex.raw is None and ex.error.startswith("oserror: ")


# --- item validation -------------------------------------------------------------------------------

def test_items_with_bad_owner_or_missing_quote_are_dropped():
    good_shaw, good_them = _item(), _item(owner="participant", speaker="SPEAKER_01")
    items = [good_shaw, _item(owner="third_party"), _item(owner=""), {k: v for k, v in _item().items()
                                                                       if k != "quote"},
             _item(quote=""), "not a dict", good_them]
    ex = extractor.run(_call(), runner=_ok_runner(items=items))
    assert ex.ok is True
    assert ex.raw["items"] == [good_shaw, good_them]  # survivors kept unchanged, in order


# --- truncation / existing -------------------------------------------------------------------------

def test_long_transcript_is_truncated_head_kept_and_flagged():
    cap = extractor.MAX_TRANSCRIPT_CHARS
    assert cap == 60_000
    transcript = "H" * cap + "TAIL_MARKER"
    runner = _ok_runner()
    ex = extractor.run(_call(transcript), runner=runner)
    prompt = runner.calls[0][1]["input"]
    assert "H" * cap in prompt and "TAIL_MARKER" not in prompt
    assert ex.ok is True and ex.raw["_truncated"] is True


def test_short_transcript_not_flagged():
    ex = extractor.run(_call(), runner=_ok_runner())
    assert "_truncated" not in ex.raw


def test_existing_occurrences_appear_in_prompt():
    existing = [{"occ": "occ_abc123", "quote": "I'll send the contract Friday", "owner": "shaw",
                 "action": "send contract"}]
    runner = _ok_runner()
    extractor.run(_call(), runner=runner, existing=existing)
    prompt = runner.calls[0][1]["input"]
    assert "occ_abc123" in prompt and "I'll send the contract Friday" in prompt
    assert "same_as_occ" in prompt


def test_no_existing_section_without_existing():
    runner = _ok_runner()
    extractor.run(_call(), runner=runner)
    assert "occ_" not in runner.calls[0][1]["input"]


def test_default_extractor_delegates_to_run(monkeypatch):
    seen = []
    monkeypatch.setattr(extractor, "run", lambda call, **kw: seen.append(call) or "sentinel")
    call = _call()
    assert extractor.default_extractor(call) == "sentinel" and seen == [call]


def test_the_extractor_child_gets_no_tmux_env(monkeypatch):
    """A manual run from a seat pane must not hand the headless CLI that pane (gm msg_8567ba74)."""
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,1,0")
    monkeypatch.setenv("TMUX_PANE", "%7")
    runner = _ok_runner()
    extractor.run(_call(), runner=runner)
    _argv, kw = runner.calls[0]
    assert "env" in kw and not [k for k in kw["env"] if k.startswith("TMUX")]
    assert kw["env"].get("PATH") == os.environ.get("PATH")


def test_the_extractor_child_gets_no_tools_no_mcp_no_settings_and_no_pane():
    """Its stdin carries a call transcript (outside speakers' words): the child must not be able to act,
    whatever binary POSTCALL_CLAUDE_BIN names (#1046)."""
    runner = _ok_runner()
    extractor.run(_call(), runner=runner, claude_bin="/opt/any-claude")
    argv, _kw = runner.calls[0]
    flags = argv[argv.index("/opt/any-claude") + 1:]
    assert flags[flags.index("--tools") + 1] == ""                  # every tool disabled
    assert "--strict-mcp-config" in flags and flags[flags.index("--setting-sources") + 1] == "local"
    assert flags.index("--tools") < flags.index("-p")
    assert argv[:5] == ["env", "-u", "TMUX", "-u", "TMUX_PANE"]
