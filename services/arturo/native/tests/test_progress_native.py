"""The progress tool group on the NATIVE path (progress_tools.py through tools.ArturoTools, next to the spending group),
against the relay suite's stub Progress app. The model's tool-call id is the app's idempotency key; the ledger keeps
arg keys only; a Progress tool is never handed over; a fenced turn keeps lookups only."""
import json
import time

import pytest

from services.arturo import progress_tools as pt
from services.arturo import spending_tools as st
from services.arturo.native import server as srv
from services.arturo.native.tests.test_spending_native import Clock, Fake
from services.arturo.native.tool_ledger import ToolLedger
from services.arturo.native.tools import ArturoTools
from services.arturo.test_progress_tools import NOTE, PROGRESS, app  # noqa: F401 — the stub app fixture


def _arturo(tmp_path):
    g = pt.ProgressTools(clock=Clock()).arm(background=False)
    t = ArturoTools(ToolLedger(tmp_path / "led"), executor=Fake(), spending=st.SpendingTools(), apps=(g,))
    t.user_fn = lambda conv: ""
    return t, g


def _run(t, b, cid, name, args):
    return t.execute(b, cid, name, json.dumps(args))


def test_verified_callers_get_the_group_next_to_spending_and_others_never(app, tmp_path):
    t, _ = _arturo(tmp_path)
    assert PROGRESS <= set(t.specs(t.bind("owner:abc", "ipad", "c1")))
    dev = t.bind("device:x", "quest", "c2")
    assert not PROGRESS & set(t.specs(dev))
    assert _run(t, dev, "call_1", "progress_list_pending", {})["error"] == "TOOL_NOT_ALLOWED"
    assert app.posts() == []


def test_the_tool_call_id_is_the_key_and_a_repeated_call_id_never_writes_twice(app, tmp_path):
    t, _ = _arturo(tmp_path)
    b = t.bind("fleet", "iphone", "c1")
    a = _run(t, b, "call_7", "progress_log_answer", {"prompt_id": "pr_15", "choice": "away", "idempotency_key": "x"})
    t.new_turn("c1")
    again = _run(t, b, "call_7", "progress_log_answer", {"prompt_id": "pr_15", "choice": "away"})
    (_, _, _, body), = app.posts("log_answer")
    assert body["idempotency_key"] == pt._key("call", "call_7") and body["idempotency_key"] != "x"
    assert a["ok"] and a["say"] == "Saved, 4 of 6." and again["ok"] and len(app.answers) == 1


def test_a_lost_response_retries_with_the_same_call_key(app, tmp_path):
    t, _ = _arturo(tmp_path)
    app.drop_next = 1
    out = _run(t, t.bind("fleet", "iphone", "c1"), "call_9", "progress_log_answer",
               {"prompt_id": "pr_15", "choice": "toward"})
    keys = [r[3]["idempotency_key"] for r in app.posts("log_answer")]
    assert out["ok"] and keys == [pt._key("call", "call_9")] * 2 and len(app.answers) == 1


def test_after_a_result_in_the_turn_lookups_run_but_writes_wait(app, tmp_path):
    t, _ = _arturo(tmp_path)
    b = t.bind("fleet", "iphone", "c1")
    assert _run(t, b, "call_1", "progress_list_pending", {})["ok"]
    assert _run(t, b, "call_2", "progress_get_today", {})["ok"]
    assert _run(t, b, "call_3", "progress_log_answer", {"prompt_id": "pr_15", "choice": "away"})["error"] == "FENCED"
    assert app.answers == []


def test_a_write_backs_a_saved_claim_and_a_question_does_not(app, tmp_path):
    t, _ = _arturo(tmp_path)
    _run(t, t.bind("fleet", "iphone", "c1"), "call_1", "progress_log_answer", {"prompt_id": "pr_15", "choice": "away"})
    assert t.backed("c1", time.time() - 5, ("action", "save"))
    out = _run(t, t.bind("fleet", "iphone", "c2"), "call_2", "progress_log_answer",
               {"prompt_id": "pr_15", "choice": "toward"})
    assert out["needs_answer"] and out["guard"] == "already_answered"
    assert not t.backed("c2", time.time() - 5, ("action", "save"))


def test_the_ledger_row_keeps_arg_keys_and_never_the_note(app, tmp_path):
    t, _ = _arturo(tmp_path)
    _run(t, t.bind("fleet", "iphone", "c1"), "call_1", "progress_log_answer",
         {"prompt_id": "pr_15", "choice": "away", "note": NOTE})
    with t.ledger._connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM tool_calls")]
    assert rows and NOTE not in json.dumps(rows, default=str) and "lighthouse" not in json.dumps(rows, default=str)
    assert json.loads(rows[0]["args_json"]) == {"arg_keys": ["choice", "note", "prompt_id"]}


def test_a_progress_tool_is_never_handed_over(app, tmp_path):
    t, _ = _arturo(tmp_path)
    runner = srv.ToolRunner.__new__(srv.ToolRunner)
    runner.tools = t
    assert runner.holds("progress_log_answer") and runner.holds("progress_list_pending")
    assert not runner.holds("remember_note")


@pytest.mark.parametrize("env", [None, "0"])
def test_off_unless_turned_on(app, tmp_path, monkeypatch, env):
    if env is None:
        monkeypatch.delenv(pt.ENABLE_ENV)
    else:
        monkeypatch.setenv(pt.ENABLE_ENV, env)
    g = pt.ProgressTools(clock=Clock()).arm(background=False)
    t = ArturoTools(ToolLedger(tmp_path / "led"), executor=Fake(), apps=(g,))
    assert not PROGRESS & set(t.specs(t.bind("fleet", "iphone", "c1"))) and app.requests == []
