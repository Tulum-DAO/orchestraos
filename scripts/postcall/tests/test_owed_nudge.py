"""No reminder card: an overdue owed row is a brief line with a nudge draft ready (gm msg_d65b9593).

The sweep never files a reminder card for an owed row. When it goes overdue, nudge.py drafts the one-line text
Shaw could send, in his voice, and stores it in the register's nudge_draft table; nothing sends it. A failed
draft is retried on later sweeps up to MAX_ATTEMPTS; a draft once made is kept. All data is synthetic."""
import json
import subprocess

from accountability import ledger as acct
from postcall import nudge, pipeline
from postcall.nudge import draft as real_draft

from .test_register_repush import DAY, LATER, clock  # noqa: F401
from .test_register_switch import NOW, _process, _two_items, led, register_mode, world  # noqa: F401


def _owed(world):
    return next(r for r in acct.open_obligations(path=world.register_path) if r["direction"] == "owed")


def test_an_overdue_owed_row_gets_a_draft_and_no_card(led, world, monkeypatch, _nudge_drafts_never_reach_the_cli):
    _process(led, world, _two_items(), monkeypatch)
    pipeline.file_register(led, world, now=LATER)
    pipeline.file_register(led, world, now=LATER + 300)
    owed = _owed(world)
    assert [e for e in world.sent if e.kind in ("remind", "repush", "note")] == []
    assert (owed["status"], owed["card_id"], owed["last_reminded_at"]) == ("open", None, LATER)
    d = nudge.get(acct, world.register_path, owed["id"])
    assert d["text"].startswith("Any news on this?") and d["source"] == "postcall" and d["attempts"] == 1
    assert _nudge_drafts_never_reach_the_cli == [owed["id"]]          # drafted once


def test_a_draft_once_made_is_kept_at_later_reminders(led, world, monkeypatch, _nudge_drafts_never_reach_the_cli):
    _process(led, world, _two_items(), monkeypatch)
    for n in range(4):
        pipeline.file_register(led, world, now=LATER + n * (3 * DAY + 60))
    assert len(_nudge_drafts_never_reach_the_cli) == 1
    assert [e for e in world.sent if e.kind == "remind"] == []


def test_a_failed_draft_is_retried_then_the_row_is_stamped_without_one(led, world, monkeypatch):
    tries = []
    monkeypatch.setattr(nudge, "draft", lambda row, ev, **kw: tries.append(row["id"]))
    _process(led, world, _two_items(), monkeypatch)
    for n in range(5):
        pipeline.file_register(led, world, now=LATER + n * 300)
    owed = _owed(world)
    assert len(tries) == nudge.MAX_ATTEMPTS
    d = nudge.get(acct, world.register_path, owed["id"])
    assert d["text"] is None and d["attempts"] == nudge.MAX_ATTEMPTS
    assert acct.get(owed["id"], path=world.register_path)["last_reminded_at"] is not None
    assert [e for e in world.sent if e.kind == "remind"] == []


def test_a_promised_row_never_gets_a_nudge(led, world, monkeypatch, _nudge_drafts_never_reach_the_cli):
    _process(led, world, _two_items(), monkeypatch)
    pipeline.file_register(led, world, now=LATER)
    promised = next(r for r in acct.open_obligations(path=world.register_path) if r["direction"] == "promised")
    assert promised["id"] not in _nudge_drafts_never_reach_the_cli


# --- nudge.draft itself, with a fake CLI ----------------------------------------------------------------

class _Runner:
    def __init__(self, rc=0, out=""):
        self.rc, self.out, self.calls = rc, out, []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        return subprocess.CompletedProcess(argv, self.rc, self.out, "")


ROW = {"id": "obl_synthetic", "person": "Dana Reyes", "what": "Dana sends the signed contract", "by_when": "2026-11-25"}
EV = [{"excerpt": "I'll get you the signed contract tomorrow.", "label": "Call"}]


def test_draft_puts_the_promise_on_stdin_never_argv_and_returns_one_line():
    run = _Runner(out=json.dumps({"draft": '  "Hey Dana, any luck with the\n signed contract?"  '}))
    assert real_draft(ROW, EV, runner=run, claude_bin="claude") == "Hey Dana, any luck with the signed contract?"
    (argv, kw), = run.calls
    assert "signed contract" not in " ".join(argv) and "signed contract" in kw["input"]
    assert "TMUX" not in kw["env"] and "TMUX_PANE" not in kw["env"]


def test_the_draft_child_gets_no_tools_no_mcp_no_settings_and_no_pane():
    """Its stdin carries an inbound quote: untrusted text must never reach a child that can act."""
    run = _Runner(out=json.dumps({"draft": "Hey Dana, the contract?"}))
    real_draft(ROW, EV, runner=run, claude_bin="/opt/any-claude")
    (argv, _), = run.calls
    i = argv.index("/opt/any-claude")
    flags = argv[i + 1:]
    assert flags[flags.index("--tools") + 1] == ""                  # every tool disabled
    assert "--strict-mcp-config" in flags and flags[flags.index("--setting-sources") + 1] == "local"
    assert flags.index("--tools") < flags.index("-p")
    assert flags == ["--tools", "", "--strict-mcp-config", "--setting-sources", "local", "-p"]   # whole, once
    assert argv[:5] == ["env", "-u", "TMUX", "-u", "TMUX_PANE"]


def test_draft_refuses_a_failed_run_bad_json_or_a_long_text():
    assert real_draft(ROW, EV, runner=_Runner(rc=1, out="")) is None
    assert real_draft(ROW, EV, runner=_Runner(out="not json")) is None
    assert real_draft(ROW, EV, runner=_Runner(out=json.dumps({"draft": "x" * (nudge.MAX_CHARS + 1)}))) is None
    assert real_draft(ROW, EV, runner=_Runner(out=json.dumps({"draft": "   "}))) is None


def test_a_runner_that_raises_is_a_failed_draft_not_a_crash():
    def boom(argv, **kw):
        raise ValueError("garbled stdout")
    assert real_draft(ROW, EV, runner=boom) is None


def test_at_most_a_few_drafts_per_sweep_the_rest_wait(led, world, monkeypatch, _nudge_drafts_never_reach_the_cli):
    ids = [acct.record(person="Dana Reyes", what=f"Dana sends item {n}", direction="owed", source="postcall",
                       source_ref=f"pocket:many#{n}", ts=NOW - 3 * DAY, by_when="2026-11-25", similar=False,
                       path=world.register_path)["id"] for n in range(pipeline.NUDGES_PER_SWEEP + 2)]
    pipeline.file_register(led, world, now=LATER)
    assert len(_nudge_drafts_never_reach_the_cli) == pipeline.NUDGES_PER_SWEEP
    pipeline.file_register(led, world, now=LATER + 300)
    assert sorted(_nudge_drafts_never_reach_the_cli) == sorted(ids)
    assert [e for e in world.sent if e.kind == "remind"] == []


def test_a_reminder_card_still_queued_from_before_never_goes_out(led, world, monkeypatch):
    from postcall.effects import Effect
    _process(led, world, _two_items(), monkeypatch)
    oid = _owed(world)["id"]
    led.plan(Effect(f"remind:{oid}", "remind", {"obligation": oid, "question": "q", "summary": "s",
                                                "options": ["Done"]}), call_id=None)
    pipeline.file_register(led, world, now=NOW + 60)
    assert [e for e in world.sent if e.kind == "remind"] == []
    assert [e["state"] for e in led.effects() if e["kind"] == "remind"] == ["obsolete"]
