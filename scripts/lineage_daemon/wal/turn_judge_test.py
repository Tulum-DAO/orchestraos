"""turn_judge: the verdict on each message a person sent, from a Claude Code session file. Synthetic fixtures only
(the parity run against real sessions happens outside this repo)."""
import json
import sys

sys.path.insert(0, "scripts")
from lineage_daemon.wal import turn_judge as TJ  # noqa: E402

_n = [0]


def _u(text, ts):
    _n[0] += 1
    return {"type": "user", "uuid": f"u{_n[0]}", "timestamp": ts, "message": {"role": "user", "content": text}}


def _a(blocks, ts, mid, stop=None, model="claude-fable-5-1", **extra):
    _n[0] += 1
    return {"type": "assistant", "uuid": f"a{_n[0]}", "timestamp": ts, **extra,
            "message": {"id": mid, "role": "assistant", "model": model, "stop_reason": stop, "content": blocks}}


def _result(tid, ts):
    _n[0] += 1
    return {"type": "user", "uuid": f"r{_n[0]}", "timestamp": ts,
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}}


def _statuses(tmp_path, rows):
    p = tmp_path / "s.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return [r["status"] for r in TJ.session_statuses(str(p))], TJ.session_statuses(str(p))


def test_a_text_reply_answers(tmp_path):
    got, _ = _statuses(tmp_path, [_u("Sample: add a footer", "2027-01-01T10:00:00Z"),
                                  _a([{"type": "text", "text": "Added the footer."}], "2027-01-01T10:00:05Z", "m1",
                                     stop="end_turn")])
    assert got == ["answered"]


def test_a_cut_turn_with_the_resume_filler_is_not_answered(tmp_path):
    # tools, then the CLI's own "No response requested." (model <synthetic>): not a reply, not activity
    got, rows = _statuses(tmp_path, [
        _u("Sample: fix the header", "2027-01-01T10:00:00Z"),
        _a([{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}], "2027-01-01T10:00:02Z", "m1"),
        _result("t1", "2027-01-01T10:00:03Z"),
        _a([{"type": "text", "text": "No response requested."}], "2027-01-01T10:01:00Z", "m2",
           stop="stop_sequence", model="<synthetic>", isApiErrorMessage=False),
    ])
    assert got == ["in_progress"]
    assert set(rows[0]) == {"ts", "uuid", "via", "status", "reply_ts", "promised", "followups"}   # no text leaves


def test_no_activity_is_unanswered_and_an_interrupt_is_interrupted(tmp_path):
    got, _ = _statuses(tmp_path, [_u("Sample one", "2027-01-01T10:00:00Z")])
    assert got == ["unanswered"]
    got, _ = _statuses(tmp_path, [_u("Sample two", "2027-01-01T10:00:00Z"),
                                  _u("[Request interrupted by user]", "2027-01-01T10:00:04Z")])
    assert got[-1] in ("interrupted", "unanswered")


def test_a_later_message_closes_the_earlier_turn(tmp_path):
    got, _ = _statuses(tmp_path, [
        _u("Sample one", "2027-01-01T10:00:00Z"),
        _a([{"type": "text", "text": "Looking."}], "2027-01-01T10:00:01Z", "m1"),
        _a([{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/x"}}], "2027-01-01T10:00:02Z", "m1"),
        _result("t1", "2027-01-01T10:00:03Z"),
        _u("Sample two", "2027-01-01T10:05:00Z"),
        _a([{"type": "text", "text": "Done."}], "2027-01-01T10:05:02Z", "m2", stop="end_turn"),
    ])
    assert got == ["answered", "answered"]


def test_a_promise_is_marked(tmp_path):
    _, rows = _statuses(tmp_path, [_u("Sample: run the suite", "2027-01-01T10:00:00Z"),
                                   _a([{"type": "text", "text": "Started it; I'll report when it finishes."}],
                                      "2027-01-01T10:00:05Z", "m1", stop="end_turn")])
    assert rows[0]["status"] == "answered" and rows[0]["promised"] is True


def test_machine_lines_are_not_a_persons_message(tmp_path):
    got, _ = _statuses(tmp_path, [_u("[MSG from gm | high] sample relay", "2027-01-01T10:00:00Z"),
                                  _a([{"type": "text", "text": "ok"}], "2027-01-01T10:00:01Z", "m1", stop="end_turn")])
    assert got == []


def test_an_unreadable_file_is_no_rows(tmp_path):
    assert TJ.session_statuses(str(tmp_path / "missing.jsonl")) == []
