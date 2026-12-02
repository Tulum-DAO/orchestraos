"""A questionnaire in history carries its questions and the answers it ended with (Shaw 2026-12-01: the phone's
approvals history showed every past decision with its answer except questionnaires, whose rows held only counts).
GET /history and the answered tab of GET /attention, on a scratch gateway with a mixed history."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from attention_testbox import Box  # noqa: E402

MENU = {"options": [{"n": "1", "label": "Tonight"}, {"n": "2", "label": "Tomorrow"},
                    {"n": "3", "label": "Other / write-in", "input_kind": "free_text"}]}


@pytest.fixture
def mixed(tmp_path, monkeypatch):
    box = Box(tmp_path, monkeypatch)
    rid = box.ledger.create(from_agent="gm", question="Ship?", worker_kind="pane")
    box.ledger.record_answer(rid, "approve", None, surface="watch", answered_by="operator")
    qid = box.qstore.create(from_agent="gm", title="Launch", questions=[
        {"prompt": "When?", "kind": "menu", "menu": MENU},
        {"prompt": "Anything else?", "kind": "free_text"},
        {"prompt": "Owner?", "kind": "menu", "menu": MENU},
        {"prompt": "Notes (optional)", "kind": "free_text", "optional": True},
    ])
    r = box.qstore.submit(qid, {1: {"option_n": "2", "answer_text": "after the call"},
                                2: {"answer_text": "ship the trials"},
                                3: {"option_n": "3", "answer_text": "pm-intentmagic"}})
    assert r and r.get("applied"), r
    return box, rid, qid


EXPECTED = [
    {"n": 1, "prompt": "When?", "kind": "menu", "option_n": "2", "answer_label": "Tomorrow",
     "answer_text": "after the call", "state": "final"},
    {"n": 2, "prompt": "Anything else?", "kind": "free_text", "option_n": None, "answer_label": None,
     "answer_text": "ship the trials", "state": "final"},
    {"n": 3, "prompt": "Owner?", "kind": "menu", "option_n": "3", "answer_label": None,     # the write-in row
     "answer_text": "pm-intentmagic", "state": "final"},
    {"n": 4, "prompt": "Notes (optional)", "kind": "free_text", "option_n": None, "answer_label": None,
     "answer_text": None, "state": None},
]


def test_history_row_of_a_questionnaire_carries_each_question_and_its_answer(mixed):
    box, rid, qid = mixed
    st, d = box.call("GET", "/history")
    assert st == 200
    rows = {r["id"]: r for r in d["history"]}
    assert rows[qid]["kind"] == "questionnaire"
    assert rows[qid]["questions"] == EXPECTED
    assert "questions" not in rows[rid]                 # approval rows are unchanged


def test_answered_tab_of_attention_carries_the_same_questions(mixed):
    box, rid, qid = mixed
    _, d = box.call("GET", "/attention", params={"tab": "answered"})
    items = {i["id"]: i for i in d["items"]}
    assert items[qid]["questions"] == EXPECTED
    assert "questions" not in items[rid]


def test_a_discarded_questionnaire_shows_its_questions_with_no_answers(tmp_path, monkeypatch):
    box = Box(tmp_path, monkeypatch)
    qid = box.qstore.create(from_agent="gm", title="Old", questions=[{"prompt": "Name?", "kind": "free_text"}])
    box.qstore.discard(qid)
    _, d = box.call("GET", "/history")
    row = next(r for r in d["history"] if r["id"] == qid)
    assert row["questions"] == [{"n": 1, "prompt": "Name?", "kind": "free_text", "option_n": None,
                                 "answer_label": None, "answer_text": None, "state": None}]


def test_a_number_label_and_a_skipped_question_never_break_the_feed(tmp_path, monkeypatch):
    """A label that is not a string (a "which year?" menu) must not drop every questionnaire from history."""
    box = Box(tmp_path, monkeypatch)
    qid = box.qstore.create(from_agent="gm", title="Year", questions=[
        {"prompt": "Which year?", "kind": "menu", "menu": {"options": [{"n": "1", "label": 2026}]}},
        {"prompt": "Why?", "kind": "free_text", "optional": True},
    ])
    assert box.qstore.submit(qid, {1: {"option_n": "1"}, 2: {"skip": True}}).get("applied")
    _, d = box.call("GET", "/history")
    q = next(r for r in d["history"] if r["id"] == qid)["questions"]
    assert q[0]["answer_label"] == "2026"
    assert q[1]["option_n"] is None and q[1]["answer_text"] is None
