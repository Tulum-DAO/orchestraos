"""RED-first: the Stop-hook digest blocks only for mail the seat has not been shown (token program A2).

Measured 2026-11-30 on the reference fleet: 748 QUEUE-DIGEST blocks in 7 days, each a forced extra turn that
re-reads the seat's context (median 275K tokens); 143 of them (19%) listed only ids already shown before. The
loop brake re-blocked on ANY change of the pending set, so acking one row re-listed the rest.
Fix under test: block only when a row was never surfaced (or its last surfacing is older than REMIND_AFTER_S),
list only those rows plus "+N still pending, shown earlier"; approval_resolved answers always surface.
"""
import json
import sqlite3
import time

from test_agent_queue_drain import _data, _mod

ENV = {"AQD_SESSION": "planner"}


def _stop(m):
    return m.run({"session_id": "s1", "stop_hook_active": False}, env=ENV)


def _ack(d, mid):
    c = sqlite3.connect(d / "state" / "tasks.db")
    c.execute("update messages set status='acknowledged' where id=?", [mid])
    c.commit(); c.close()


def _add(d, mid, typ="task_request", age_s=120, md="{}"):
    c = sqlite3.connect(d / "state" / "tasks.db")
    ts = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - age_s))
    c.execute("insert into messages values (?,?,?,?,?,?,?,?,?,?)",
              (mid, "gm", "planner", typ, f"subject {mid}", "body", "pending", ts, None, md))
    c.commit(); c.close()


def test_an_ack_never_re_lists_rows_already_shown(tmp_path, monkeypatch):
    d = _data(tmp_path, pending=2)
    monkeypatch.setenv("ORCHESTRA_DIR", str(d))
    m = _mod()
    first = _stop(m)
    assert first and "msg_0" in first["reason"] and "msg_1" in first["reason"]
    _ack(d, "msg_0")                       # the set shrinks: {msg_1}
    assert not _stop(m)                    # msg_1 was shown already: no forced turn


def test_a_new_row_is_listed_alone_with_a_count_of_the_rest(tmp_path, monkeypatch):
    d = _data(tmp_path, pending=2)
    monkeypatch.setenv("ORCHESTRA_DIR", str(d))
    m = _mod()
    assert _stop(m)
    _add(d, "msg_new")
    out = _stop(m)
    assert out and out["decision"] == "block"
    assert "msg_new" in out["reason"]
    assert "msg_0 |" not in out["reason"] and "msg_1 |" not in out["reason"]
    assert "+2 still pending, shown earlier" in out["reason"]


def test_a_row_shown_long_ago_is_reminded(tmp_path, monkeypatch):
    d = _data(tmp_path, pending=0)
    old = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 7200))
    _add(d, "msg_old", md=json.dumps({"surfaced_by": "stop-hook:planner", "hook_surfaced_at": old,
                                       "batch_id": "b0"}))
    monkeypatch.setenv("ORCHESTRA_DIR", str(d))
    m = _mod()
    out = _stop(m)
    assert out and "msg_old" in out["reason"]


def test_an_answer_always_surfaces_even_if_stamped(tmp_path, monkeypatch):
    d = _data(tmp_path, pending=0)
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    _add(d, "msg_ans", typ="approval_resolved", age_s=0,
         md=json.dumps({"surfaced_by": "stop-hook:planner", "hook_surfaced_at": now, "batch_id": "b0"}))
    monkeypatch.setenv("ORCHESTRA_DIR", str(d))
    m = _mod()
    out = _stop(m)
    assert out and "msg_ans" in out["reason"]
