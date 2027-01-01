"""Every refused native tool step keeps its refusal code (gm ruling 2027-01-01, logging only).

The wait map of real GPT-Live calls found tool asks that never reached the ledger: refused before run_once, with the
code kept only in memory (the last 5 in the tool strip), so a third of the slow chains could only be guessed at from
timing. A refusal now writes one ledger row (call id, conversation, tool name, code; never the arguments) and the call
report lists this call's refusals."""
import json
import logging

from services.arturo.native.tool_ledger import ToolLedger

from .test_native import SPAWN, _fleet, _session, _tools


def _codes(t, conv="c1"):
    return [(r["tool_call_id"], r["name"], r["code"]) for r in t.ledger.refusals_for(conv)]


def test_a_fenced_action_is_recorded_with_its_code(tmp_path):
    t, ex = _tools(tmp_path, spoken="I'll start research bot")
    b = _fleet(t)
    assert t.execute(b, "c1", "list_agents", "{}")["ok"]
    assert t.execute(b, "c2", "spawn_agent", json.dumps(SPAWN))["error"] == "FENCED"
    assert _codes(t) == [("c2", "spawn_agent", "FENCED")]


def test_each_early_refusal_is_recorded_and_no_arguments_are_kept(tmp_path):
    t, _ = _tools(tmp_path)
    b = _fleet(t)
    t.execute(b, "k1", "kill_agent", json.dumps({"session_name": "secret-seat"}))
    t.execute(b, "b1", "remember_note", "not json")
    t.execute(b, "p1", "knowledge", json.dumps({"principal": "fleet"}))
    t.execute(b, "", "knowledge", "{}")
    rows = t.ledger.refusals_for("c1")
    assert [(r["tool_call_id"], r["code"]) for r in rows] == [
        ("k1", "NEEDS_A_CARD"), ("b1", "BAD_ARGUMENTS"), ("p1", "PRINCIPAL_IN_ARGS"), ("", "NO_CALL_ID")]
    assert "secret-seat" not in json.dumps(rows)
    assert set(rows[0]) == {"tool_call_id", "conversation_id", "name", "code", "created"}


def test_refusals_are_scoped_to_their_conversation(tmp_path):
    t, _ = _tools(tmp_path)
    t.execute(_fleet(t, "a"), "x1", "kill_agent", "{}")
    t.execute(_fleet(t, "b"), "x2", "kill_agent", "{}")
    assert _codes(t, "a") == [("x1", "kill_agent", "NEEDS_A_CARD")]
    assert _codes(t, "b") == [("x2", "kill_agent", "NEEDS_A_CARD")]


def test_a_refusal_survives_a_new_ledger_on_the_same_store(tmp_path):
    """Persisted, not in memory: a restarted service (a new ToolLedger on the same directory) still has the row."""
    t, _ = _tools(tmp_path)
    t.execute(_fleet(t), "k1", "kill_agent", "{}")
    assert [r["code"] for r in ToolLedger(tmp_path / "led").refusals_for("c1")] == ["NEEDS_A_CARD"]


def test_a_refusal_is_logged_with_its_code(tmp_path, caplog):
    t, _ = _tools(tmp_path)
    with caplog.at_level(logging.INFO, logger="arturo-native"):
        t.execute(_fleet(t), "k1", "kill_agent", "{}")
    assert any("TOOL-REFUSED NEEDS_A_CARD kill_agent" in r.getMessage() and "call=k1" in r.getMessage()
               for r in caplog.records)


def test_a_broken_ledger_write_never_breaks_the_refusal(tmp_path, monkeypatch):
    t, ex = _tools(tmp_path)

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(t.ledger, "record_refusal", boom)
    out = t.execute(_fleet(t), "k1", "kill_agent", "{}")
    assert out["error"] == "NEEDS_A_CARD" and ex.calls == []


def test_the_spawn_cap_refusal_is_recorded(tmp_path):
    t, _ = _tools(tmp_path, spoken="I'll start research bot")
    t.spawn_per_session = 0
    b = _fleet(t)
    out = t.execute(b, "s1", "spawn_agent", json.dumps(SPAWN))
    assert out["error"] == "SPAWN_CAP"
    assert _codes(t) == [("s1", "spawn_agent", "SPAWN_CAP")]


def test_the_call_report_lists_this_calls_refusals(tmp_path):
    """session.report() carries this call's refusals, not another call's (the report file is what the wait map reads)."""
    t, _ = _tools(tmp_path)
    t.execute(_fleet(t, "other"), "o1", "kill_agent", "{}")
    sess, _feed, _fx = _session(t, "c1")
    t.execute(sess.binding, "k1", "kill_agent", "{}")
    assert [(r["tool_call_id"], r["name"], r["code"]) for r in sess.report()["refused"]] == [
        ("k1", "kill_agent", "NEEDS_A_CARD")]
