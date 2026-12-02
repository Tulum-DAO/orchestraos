"""A menu card the bridge mirrored from a Claude Code AskUserQuestion clears as soon as the agent's own log shows that
question answered, with the answer's time as answered_at (menu_answer_evidence + menu_bridge.reconcile_orphans).
Without that evidence the grace decides as before, and the card still gets an answered_at (when the menu was first
seen gone). Synthetic logs only; the store is a real ApprovalStore in tmp_path."""
import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import menu_answer_evidence as E  # noqa: E402
import menu_bridge as mb  # noqa: E402
from approval_schema import ApprovalStore  # noqa: E402

SID = "00000000-0000-4000-8000-000000000001"
SESSION = "builder-x"
Q = "Which branch should the fix go on?"
CREATED = "2026-01-01T00:00:00+00:00"   # the card, made after the ask was shown
ASKED = "2026-01-01T00:00:00Z"
ANSWERED = "2026-01-01T00:01:00Z"


@pytest.fixture(autouse=True)
def _fenced_log(tmp_path, monkeypatch):
    monkeypatch.setenv("MENU_RECONCILE_LOG_PATH", str(tmp_path / "menu-reconcile.log"))


def _ask(tid, question=Q, ts=ASKED):
    return {"type": "assistant", "timestamp": ts, "message": {"content": [
        {"type": "tool_use", "id": tid, "name": "AskUserQuestion",
         "input": {"questions": [{"question": question, "options": [{"label": "main"}, {"label": "a branch"}]}]}}]}}


def _result(tid, ts=ANSWERED):
    return {"type": "user", "timestamp": ts, "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": "User has answered: main"}]}}


def _log(tmp_path, *records):
    d = tmp_path / "projects" / "-home-x-repo"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{SID}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    return str(tmp_path / "projects")


# ---------------- the log reader ----------------
def test_an_answered_ask_gives_its_result_time(tmp_path):
    projects = _log(tmp_path, _ask("t1"), _result("t1"))
    assert E.answered_at(SID, Q, projects) == ANSWERED


def test_the_question_matches_with_whitespace_and_case_ignored(tmp_path):
    projects = _log(tmp_path, _ask("t1"), _result("t1"))
    assert E.answered_at(SID, "  which branch should\nthe fix go ON? ", projects) == ANSWERED


def test_an_ask_without_a_result_is_no_evidence(tmp_path):
    assert E.answered_at(SID, Q, _log(tmp_path, _ask("t1"))) is None


def test_another_question_answered_is_no_evidence(tmp_path):
    projects = _log(tmp_path, _ask("t1", question="Something else?"), _result("t1"))
    assert E.answered_at(SID, Q, projects) is None


def test_the_same_question_asked_again_must_be_answered_again(tmp_path):
    projects = _log(tmp_path, _ask("t1"), _result("t1"), _ask("t2", ts="2026-01-01T00:05:00Z"))
    assert E.answered_at(SID, Q, projects) is None
    projects = _log(tmp_path, _ask("t1"), _result("t1"), _ask("t2"), _result("t2", ts="2026-01-01T00:06:00Z"))
    assert E.answered_at(SID, Q, projects) == "2026-01-01T00:06:00Z"


def test_a_missing_log_or_a_path_shaped_session_id_is_no_evidence(tmp_path):
    projects = _log(tmp_path, _ask("t1"), _result("t1"))
    assert E.answered_at("0" * 36, Q, projects) is None
    assert E.answered_at("../*", Q, projects) is None
    assert E.answered_at(None, Q, projects) is None


def test_a_torn_line_is_skipped(tmp_path):
    projects = _log(tmp_path, _ask("t1"))
    path = os.path.join(projects, "-home-x-repo", f"{SID}.jsonl")
    with open(path, "a") as f:
        f.write('{"type": "user", "message": {"content": [{"type": "tool_res\n')
        f.write(json.dumps(_result("t1")) + "\n")
    assert E.answered_at(SID, Q, projects) == ANSWERED


# ---------------- the reconcile fast lane ----------------
@pytest.fixture
def store(tmp_path):
    s = ApprovalStore(db_path=str(tmp_path / "approvals.db"))
    s.migrate()
    return s


def _card(store, hexs="abc", created=CREATED):
    op_key = f"menu:{SESSION}:{hexs}"
    rid = store.create(from_agent=SESSION, question=Q, op_key=op_key, worker_kind="pane", kind="menu",
                       menu={"question": Q, "options": [{"n": "1", "label": "main"}]}, origin="menu_bridge",
                       provider_session_id=SID)
    with sqlite3.connect(store.db_path) as c:
        c.execute("UPDATE approval_requests SET created_at=? WHERE id=?", [created, rid])
    return rid, op_key


def _tick(store, op_key, now, evidence_fn, **kw):
    return mb.reconcile_orphans(store, {op_key}, set(), now=now, grace_ticks=3, grace_s=180,
                                scanned_sessions={SESSION}, evidence_fn=evidence_fn, **kw)


def test_a_card_answered_in_the_pane_clears_on_the_first_tick_with_the_answer_time(store):
    rid, op_key = _card(store)
    seen = []

    def evidence(question, sid):
        seen.append((question, sid))
        return ANSWERED

    assert _tick(store, op_key, 1_000_000.0, evidence) == [op_key]
    row = store.get(rid)
    assert row["status"] == "resolved_elsewhere" and row["answered_at"] == ANSWERED
    assert seen == [(Q, SID)]


def test_the_default_evidence_reads_the_agent_log(store, tmp_path, monkeypatch):
    monkeypatch.setattr(E, "CLAUDE_PROJECTS", _log(tmp_path, _ask("t1"), _result("t1")))
    rid, op_key = _card(store)
    assert mb.reconcile_orphans(store, {op_key}, set(), now=1_000_000.0, grace_ticks=3, grace_s=180,
                                scanned_sessions={SESSION}) == [op_key]
    assert store.get(rid)["answered_at"] == ANSWERED


def test_without_evidence_the_grace_decides_and_answered_at_is_when_it_was_first_gone(store):
    from datetime import datetime, timezone
    rid, op_key = _card(store)
    t0 = 1_000_000.0
    assert _tick(store, op_key, t0, lambda q, s: None) == []
    assert _tick(store, op_key, t0 + 60, lambda q, s: None) == []
    assert store.get(rid)["status"] == "pending"
    assert _tick(store, op_key, t0 + 200, lambda q, s: None) == [op_key]
    row = store.get(rid)
    assert row["status"] == "resolved_elsewhere"
    assert row["answered_at"] == datetime.fromtimestamp(t0, tz=timezone.utc).isoformat()


def test_a_broken_evidence_reader_falls_back_to_the_grace(store):
    rid, op_key = _card(store)

    def boom(question, sid):
        raise RuntimeError("log unreadable")

    assert _tick(store, op_key, 1_000_000.0, boom) == []
    assert store.get(rid)["status"] == "pending"


def test_a_menu_still_on_screen_is_never_cleared_by_evidence(store):
    rid, op_key = _card(store)
    assert mb.reconcile_orphans(store, {op_key}, {op_key}, now=1_000_000.0, grace_ticks=3, grace_s=180,
                                scanned_sessions={SESSION}, evidence_fn=lambda q, s: ANSWERED) == []
    assert store.get(rid)["status"] == "pending"


def test_an_answer_already_recorded_is_kept(store):
    rid, op_key = _card(store)
    assert store.record_answer(rid, "option", None, option_n="1")
    assert _tick(store, op_key, 1_000_000.0, lambda q, s: ANSWERED) == []
    row = store.get(rid)
    assert row["status"] == "answered" and row["answered_at"] != ANSWERED


def test_an_answer_from_before_the_card_was_made_is_no_evidence(store):
    # An earlier ask of the same question, answered before this card existed, must not clear it.
    rid, op_key = _card(store, created="2026-01-01T00:02:00+00:00")
    assert _tick(store, op_key, 1_000_000.0, lambda q, s: ANSWERED) == []
    assert store.get(rid)["status"] == "pending"
    rid2, op_key2 = _card(store, hexs="def", created=ANSWERED.replace("Z", "+00:00"))
    assert _tick(store, op_key2, 1_000_000.0, lambda q, s: ANSWERED) == []     # at the same instant: not after
    assert store.get(rid2)["status"] == "pending"


def test_an_unparseable_answer_time_is_no_evidence(store):
    rid, op_key = _card(store)
    assert _tick(store, op_key, 1_000_000.0, lambda q, s: "yesterday") == []
    assert store.get(rid)["status"] == "pending"
