"""One push per call with every promise on it (promise_push.py): rows with no agent offer reach the
owner too, grouped by person, the other side's promises listed, no "someone you mentioned". Shadow
renders to a file and sends nothing; live files one plain human task per call, once. All data is
synthetic."""
import json
import os
import time

import pytest

from accountability import ledger as acct
from postcall import effects, ledger, pipeline, promise_push

from . import _calls

NOW = 1796200000    # 2026-12-02, mid-morning local: outside quiet hours
CALL_TS = 1795950000


@pytest.fixture(autouse=True)
def register_mode(monkeypatch):
    monkeypatch.setenv("POSTCALL_CARDS", "register")


@pytest.fixture
def world(tmp_path):
    w = effects.Recorder()
    w.register_path = str(tmp_path / "register" / "obligations.db")
    return w


@pytest.fixture
def led(tmp_path):
    return ledger.Ledger(str(tmp_path / "ledger.db"))


def _row(oid, person, what, direction="promised", status="open", card_id=None, by_when=None):
    return {"id": oid, "person": person, "what": what, "direction": direction, "status": status,
            "card_id": card_id, "by_when": by_when}


# --------------------------------------------------------------------------- render

def test_every_live_promise_is_listed_by_person_with_theirs_after():
    rows = [_row("o1", "Dana Reyes", "Send Dana the pricing deck", status="offered", card_id="apr_1"),
            _row("o2", "Dana Reyes", "Call Dana back after the board meeting"),
            _row("o3", "Dana Reyes", "Dana will send Shaw the signed contract", direction="owed"),
            _row("o4", "Dana Reyes", "Book the dinner", status="done")]
    p = promise_push.render("pocket:c1", "Pricing Sync", CALL_TS, rows, tz="America/Cancun", label="Local")
    assert p["task"] == "Your call with Dana Reyes: 2 things you said you'd do"
    body = p["summary"].splitlines()
    assert body[0].startswith("Due: ") and body[0].endswith(" Local") and "ET" not in p["summary"]
    i = body.index("Dana Reyes:")
    assert body[i + 1] == "- Send them the pricing deck (an agent offer is waiting)"
    assert body[i + 2] == "- Call them back after the board meeting"
    assert "- Dana Reyes: send you the signed contract" in body[body.index("They said they'd do:"):]
    assert "Book the dinner" not in p["summary"]
    assert "Open the recording: https://app.heypocket.com/app/recordings/c1" in body
    assert p["obligations"] == ["o1", "o2", "o3"]


def test_no_date_is_due_the_evening_of_the_call_and_a_stated_one_wins():
    rows = [_row("o1", "Dana Reyes", "Send the deck")]
    p = promise_push.render("pocket:c1", "t", CALL_TS, rows, tz="America/Cancun", label="Local")
    assert p["due_ts"].endswith("02:00:00+00:00")           # 21:00 local (UTC-5) on the call's day
    rows += [_row("o2", "Dana Reyes", "Send the contract", by_when="2026-11-30 12:00"),
             _row("o3", "Dana Reyes", "Send the invoice", by_when="2026-11-29 09:00")]
    p = promise_push.render("pocket:c1", "t", CALL_TS, rows, tz="America/Cancun", label="Local")
    assert p["due_ts"] == "2026-11-29T14:00:00+00:00" and p["due_source"] == "the earliest date you gave"


def test_an_unnamed_row_takes_the_one_person_the_call_names():
    unk = acct.UNKNOWN_PERSON
    rows = [_row("o1", "Dana Reyes", "Send the deck"), _row("o2", unk, "Call the counterpart back")]
    p = promise_push.render("pocket:c1", "t", CALL_TS, rows, unknown=unk, tz="America/Cancun", label="Local")
    assert unk not in p["summary"] and "- Call them back" in p["summary"]
    assert "Dana Reyes:\n- Send the deck\n- Call them back" in p["summary"] and "other person" not in p["summary"]


def test_an_unnamed_row_takes_the_one_named_speaker_else_the_neutral_wording(monkeypatch):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Sam Rivera")
    unk = acct.UNKNOWN_PERSON
    rows = [_row("o1", unk, "Call the counterpart back")]
    t = "**Sam Rivera** _[00:01]_\nhi\n\n**Lee Park** _[00:02]_\nhey\n\n**Speaker 3** _[00:03]_\nyo\n"
    p = promise_push.render("pocket:c1", "t", CALL_TS, rows, transcript=t, unknown=unk, tz="America/Cancun",
                            label="Local")
    assert p["task"] == "Your call with Lee Park: 1 thing you said you'd do"
    p = promise_push.render("pocket:c1", "t", CALL_TS, rows, transcript="**SPEAKER_00** _[00:01]_\nhi\n",
                            unknown=unk, tz="America/Cancun", label="Local")
    assert unk not in p["summary"] and unk not in p["task"]
    assert "The other person on your " in p["summary"] and p["task"].startswith("Your call with the other person:")


def test_a_call_with_only_their_promises_gets_no_push():
    rows = [_row("o1", "Dana Reyes", "Dana will send the contract", direction="owed")]
    assert promise_push.render("pocket:c1", "t", CALL_TS, rows, tz="America/Cancun", label="Local") is None


# --------------------------------------------------------------------------- the sweep step

def _record_call(led, world, monkeypatch, call_id="pocket:c1"):
    _calls.verified(monkeypatch)
    call, ex = _calls.call([
        _calls.item("I'll send you the pricing deck by Friday.", text="Send Dana the pricing deck"),
        _calls.item("I'll call you back after the board meeting.", text="Call Dana back after the board meeting",
                    deliverable="call back", operation="call", action_type="call", timeframe=""),
    ], call_id=call_id)
    assert pipeline.process(call, ledger=led, extractor=ex, effects=world).status == "recorded"
    return call


def test_off_by_default_does_nothing(led, world, monkeypatch):
    call = _record_call(led, world, monkeypatch)
    assert promise_push.plan(led, world, calls=[call], now=NOW) == []
    assert [e for e in world.sent if e.kind == "promises"] == []


def test_shadow_renders_a_file_once_and_sends_nothing(led, world, monkeypatch):
    monkeypatch.setenv("POSTCALL_PROMISE_PUSH", "shadow")
    assert promise_push.plan(led, world, now=NOW) == []          # switched on before the call
    call = _record_call(led, world, monkeypatch)
    assert promise_push.plan(led, world, calls=[call], now=NOW) == ["pocket:c1"]
    assert promise_push.plan(led, world, calls=[call], now=NOW) == []
    assert [e for e in world.sent if e.kind == "promises"] == []
    (name,) = os.listdir(promise_push.shadow_dir())
    push = json.load(open(os.path.join(promise_push.shadow_dir(), name)))
    assert push["task"] == "Your call with Dana Reyes: 2 things you said you'd do"


def test_live_files_one_push_per_call_and_never_a_second(led, world, monkeypatch):
    monkeypatch.setenv("POSTCALL_PROMISE_PUSH", "live")
    assert promise_push.plan(led, world, now=NOW) == []          # switched on before the call
    call = _record_call(led, world, monkeypatch)
    assert promise_push.plan(led, world, calls=[call], now=NOW) == ["pocket:c1"]
    assert promise_push.plan(led, world, calls=[call], now=NOW) == []
    (sent,) = [e for e in world.sent if e.kind == "promises"]
    assert sent.effect_id == "promises:pocket:c1" and len(sent.payload["obligations"]) == 2
    assert "Dana Reyes:" in sent.payload["summary"]


def test_calls_first_seen_before_the_switch_are_never_pushed(led, world, monkeypatch):
    call = _record_call(led, world, monkeypatch)                          # seen while the feature was off
    monkeypatch.setenv("POSTCALL_PROMISE_PUSH", "live")
    assert promise_push.plan(led, world, calls=[call], now=NOW) == []     # switched on: no backfill
    later = _record_call(led, world, monkeypatch, call_id="pocket:c2")    # the same second is fine: rowid
    assert promise_push.plan(led, world, calls=[call, later], now=NOW) == ["pocket:c2"]
    assert [e.effect_id for e in world.sent if e.kind == "promises"] == ["promises:pocket:c2"]


def test_a_held_push_is_never_sent_once_the_switch_is_off(led, monkeypatch):
    class Held(effects.Recorder):
        throttled = True
    world = Held()
    led.plan(effects.Effect("promises:pocket:c9", "promises", {"task": "t"}), call_id="pocket:c9")
    monkeypatch.delenv("POSTCALL_PROMISE_PUSH", raising=False)
    led.run_pending(world)
    assert world.sent == [] and led.effects()[0]["state"] == "obsolete"


def test_an_unnamed_row_stays_neutral_when_the_call_has_two_other_people(monkeypatch):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Sam Rivera")
    unk = acct.UNKNOWN_PERSON
    rows = [_row("o1", "Dana Reyes", "Send the deck"), _row("o2", unk, "Send the counterpart the invoice")]
    t = "**Sam Rivera** _[00:01]_\nhi\n\n**Dana Reyes** _[00:02]_\nhey\n\n**Lee Park** _[00:03]_\nyo\n"
    p = promise_push.render("pocket:c1", "t", CALL_TS, rows, transcript=t, unknown=unk, tz="America/Cancun",
                            label="Local")
    assert "Dana Reyes:\n- Send the deck\n\nThe other person on your " in p["summary"]
    t = "**Sam Rivera** _[00:01]_\nhi\n\n**Dana** _[00:02]_\nhey\n"           # first name only: same person
    p = promise_push.render("pocket:c1", "t", CALL_TS, rows, transcript=t, unknown=unk, tz="America/Cancun",
                            label="Local")
    assert "Dana Reyes:\n- Send the deck\n- Send them the invoice" in p["summary"]
    t = "**Sam Rivera** _[00:01]_\nhi\n\n**Dana** _[00:02]_\nx\n\n**Dana Whitfield** _[00:03]_\nhey\n"  # two Danas
    p = promise_push.render("pocket:c1", "t", CALL_TS, rows, transcript=t, unknown=unk, tz="America/Cancun",
                            label="Local")
    assert "Dana Reyes:\n- Send the deck\n\nThe other person on your " in p["summary"]


def test_quiet_hours_hold_the_push(led, monkeypatch):
    from postcall import ledger as ledger_mod

    class Held(effects.Recorder):
        throttled = True
    monkeypatch.setattr(ledger_mod.Ledger, "_quiet", lambda self: True)
    world = Held()
    monkeypatch.setenv("POSTCALL_PROMISE_PUSH", "live")
    led.plan(effects.Effect("promises:pocket:c9", "promises", {"task": "t"}), call_id="pocket:c9")
    led.run_pending(world)
    assert world.sent == [] and led.effects()[0]["state"] == "planned"


# --------------------------------------------------------------------------- the live CLI call

def test_the_live_push_is_a_human_task_with_its_rows_and_no_text_in_argv(tmp_path, monkeypatch):
    cli = tmp_path / "approval.py"
    cli.write_text('p.add_argument("--summary-file")\n')
    monkeypatch.setenv("POSTCALL_APPROVAL_CLI", str(cli))
    calls = []

    class Done:
        returncode, stdout, stderr = 0, "apr_9\n", ""
    monkeypatch.setattr(effects._subprocess, "run", lambda argv, *a, **kw: calls.append((argv, kw)) or Done())
    push = promise_push.render("pocket:c1", "t", CALL_TS, [_row("o1", "Dana Reyes", "Send Dana the 4417 deck")],
                               tz="America/Cancun", label="Local")
    assert effects.Live().send(effects.Effect("promises:pocket:c1", "promises", push)) == "apr_9"
    (argv, kw), = calls
    assert argv[2] == "human-task" and argv[argv.index("--feature") + 1] == "post_call_promises"
    assert argv[argv.index("--op-key") + 1] == "promises:pocket:c1"
    ev = json.loads(argv[argv.index("--evidence") + 1])
    assert ev["obligations"] == ["o1"] and ev["call_id"] == "pocket:c1" and ev["due_ts"] == push["due_ts"]
    assert not any("4417" in a for a in argv) and "4417" in kw["input"]


def test_the_sweep_runs_the_push_step_after_filing_with_the_calls_it_loaded(tmp_path, monkeypatch, fixture_dir):
    from postcall import sweep

    from .test_sweep import NOW as SWEEP_NOW, START, _add_call
    state, root = tmp_path / "state", tmp_path / "pocket"
    root.mkdir()
    monkeypatch.setenv("POSTCALL_STATE_DIR", str(state))
    monkeypatch.setenv("POCKET_ROOT", str(root))
    monkeypatch.setenv("POSTCALL_MODE", "test")
    sweep.ensure_start_ts(effects.ledger_path("test"), START)
    _add_call(fixture_dir, root, "call-a")
    order = []
    monkeypatch.setattr(pipeline, "file_register", lambda led, adapter, now=None: order.append("file"))
    monkeypatch.setattr(promise_push, "plan",
                        lambda led, adapter, calls=(), now=None: order.append(("push", [c.call_id for c in calls])) or [])

    def extractor(call):
        from postcall import extract
        return extract.Extraction(ok=True, raw={"shaw_label": "SPEAKER_00", "shaw_label_evidence": "", "items": []})
    out = sweep.run_once(now=SWEEP_NOW, extractor=extractor, adapter=effects.Recorder())
    assert out["status"] == "ok" and out["promise_push"] == []
    assert order[0] == "file" and order[1][0] == "push" and len(order[1][1]) == 1


def test_a_row_is_listed_once_and_a_longer_proper_name_keeps_its_first_name():
    rows = [_row("o1", "Lee Park", "Reconnect Threads for Lee Novak and send Lee the logins"),
            _row("o1", "Lee Park", "Reconnect Threads for Lee Novak and send Lee the logins")]
    p = promise_push.render("pocket:c1", "t", CALL_TS, rows, tz="America/Cancun", label="Local")
    assert p["task"].endswith(": 1 thing you said you'd do") and p["obligations"] == ["o1"]
    assert "- Reconnect Threads for Lee Novak and send them the logins" in p["summary"]


def test_a_cli_without_summary_file_refuses_rather_than_put_promises_in_argv(tmp_path, monkeypatch):
    cli = tmp_path / "approval.py"
    cli.write_text('p.add_argument("--summary")\n')
    monkeypatch.setenv("POSTCALL_APPROVAL_CLI", str(cli))
    calls = []
    monkeypatch.setattr(effects._subprocess, "run", lambda argv, *a, **kw: calls.append(argv))
    push = promise_push.render("pocket:c1", "t", CALL_TS, [_row("o1", "Dana Reyes", "Send the deck")],
                               tz="America/Cancun", label="Local")
    with pytest.raises(RuntimeError, match="summary-file"):
        effects.Live().send(effects.Effect("promises:pocket:c1", "promises", push))
    assert calls == []


def test_a_first_name_row_with_two_full_named_speakers_is_two_people(monkeypatch):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", "Sam Rivera")
    rows = [_row("o1", "Dana", "Send the deck")]
    t = "**Sam Rivera** _[00:01]_\nhi\n\n**Dana Reyes** _[00:02]_\nx\n\n**Dana Whitfield** _[00:03]_\nhey\n"
    assert promise_push.resolve_person(rows, t, acct.UNKNOWN_PERSON) is None
    t = "**Sam Rivera** _[00:01]_\nhi\n\n**Dana Reyes** _[00:02]_\nx\n"
    assert promise_push.resolve_person(rows, t, acct.UNKNOWN_PERSON) == "Dana Reyes"


def test_odd_person_values_never_crash_the_resolution():
    rows = [{"person": ["Dana"]}, {"person": {"n": 1}}, {"person": "   "}, {"person": None}, {}]
    assert promise_push.resolve_person(rows, "", acct.UNKNOWN_PERSON) is None
    assert promise_push.resolve_person(rows + [{"person": "Dana Reyes"}], "", acct.UNKNOWN_PERSON) == "Dana Reyes"
