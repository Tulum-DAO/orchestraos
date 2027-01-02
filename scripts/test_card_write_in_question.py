"""A card write-in that is a QUESTION keeps the decision open (gm msg_bd1ba385; GO A msg_72867f73).

Twice on 2027-01-02 the operator typed a question into a decision card's write-in; each one closed the card, so his real
choice lost its card. Now words on an agent-posted menu card's free-text option that end in "?" go to the card's
author as a question (seat mail from approval-loop, a machine line in its chat) and the card stays pending with its
options. A statement, a pick with a comment, and a terminal menu's write-in are answered exactly as before.
Runs the REAL apply_answer on a real ApprovalStore in a temp database; the mail send is faked, no resume is fired.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import watch_gateway as G  # noqa: E402
from approval_schema import ApprovalStore  # noqa: E402

MENU = {"question": "Refresh cadence for the sample audience?", "options": [
    {"n": "1", "label": "Daily (recommended)", "input_kind": "direct"},
    {"n": "2", "label": "Weekly", "input_kind": "direct"},
    {"n": "3", "label": "Leave off", "input_kind": "direct"},
    {"n": "4", "label": "Other / Write-in...", "input_kind": "free_text"}]}
QUESTION = "Wait, the tool has a native refresh, are you saying it doesn't work?"


@pytest.fixture
def store(tmp_path):
    s = ApprovalStore(db_path=str(tmp_path / "t.db"))
    s.migrate()
    return s


@pytest.fixture(autouse=True)
def a_person(monkeypatch):
    """The caller is a person unless a test says otherwise (the same check as a reply card's Send)."""
    import answer_caller
    monkeypatch.setattr(answer_caller, "self_caller", lambda: answer_caller.PERSON)
    # run from an agent seat, the real chain shows its runtime and would refuse everyone (review #1089 r2)
    monkeypatch.setattr(answer_caller, "runtime_above", lambda pid=None, proc=None: "")


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(G, "_send_card_question", lambda row, text: out.append((row["id"], row["from_agent"], text))
                        or f"msg_test_{len(out)}")
    return out


def _card(store, op_key="sample-refresh", origin=None):
    return store.create(from_agent="dev-demo", question=MENU["question"], worker_kind="pane", kind="menu",
                        menu=MENU, options=[o["label"] for o in MENU["options"]], op_key=op_key, origin=origin)


def _answer(store, rid, **kw):
    kw.setdefault("answered_by", "operator")
    return G.apply_answer(store, rid, "option", fire=False, surface="web", **kw)


def test_a_question_in_the_write_in_keeps_the_card_open_and_reaches_its_author(store, sent):
    rid = _card(store)
    r = _answer(store, rid, option_n="4", answer_text=QUESTION)
    assert r["ok"] is True and r["applied"] is False and r["asked"] is True
    assert r["sent_to"] == "dev-demo" and r["message_id"] == "msg_test_1"
    row = store.get(rid)
    assert row["status"] == "pending"
    assert not row.get("answer") and not row.get("answer_text") and not row.get("option_n") and not row.get("answered_at")
    assert sent == [(rid, "dev-demo", QUESTION)]
    asked = json.loads(row["evidence"])["asked"]
    assert [a["text"] for a in asked] == [QUESTION] and asked[0]["surface"] == "web"
    assert asked[0]["message_id"] == "msg_test_1"
    # his pick still lands on the same card
    r = _answer(store, rid, option_n="1")
    assert r["ok"] is True and r["applied"] is True
    assert store.get(rid)["status"] == "answered" and store.get(rid)["option_n"] == "1"


def test_words_alone_that_ask_go_through_the_write_in_and_are_a_question_too(store, sent):
    rid = _card(store)
    r = _answer(store, rid, answer_text="Is the daily refresh actually happening on their side?")
    assert r["asked"] is True and store.get(rid)["status"] == "pending" and len(sent) == 1


def test_a_write_in_that_is_a_statement_is_answered_as_before(store, sent):
    rid = _card(store)
    r = _answer(store, rid, option_n="4", answer_text="weekly, weekdays only")
    assert r["ok"] is True and r["applied"] is True and not r.get("asked")
    row = store.get(rid)
    assert row["status"] == "answered" and row["answer_text"] == "weekly, weekdays only"
    assert sent == []


def test_a_question_that_ends_in_a_choice_is_a_choice(store, sent):
    rid = _card(store)
    r = _answer(store, rid, option_n="4", answer_text="Does it work there? Weekly then.")
    assert r["applied"] is True and sent == []


def test_a_terminal_menu_write_in_with_a_question_is_answered_as_before(store, sent):
    rid = _card(store, op_key="menu:dev-demo:0123456789abcdef", origin="menu_bridge")
    r = _answer(store, rid, option_n="4", answer_text="why not both?")
    assert r["ok"] is True and r["applied"] is True and not r.get("asked")
    assert store.get(rid)["status"] == "answered" and sent == []


def test_a_direct_pick_with_a_question_as_its_comment_is_answered(store, sent):
    rid = _card(store)
    r = _answer(store, rid, option_n="2", answer_text="weekly, ok?")
    assert r["ok"] is True and r["applied"] is True and not r.get("asked")
    assert store.get(rid)["status"] == "answered" and sent == []


def test_only_a_person_asks_a_rule_or_agent_answer_is_recorded_as_before(store, sent):
    rid = _card(store)
    r = _answer(store, rid, option_n="4", answer_text="should I?", answered_by="rule:r1")
    assert r["applied"] is True and sent == []


def test_a_question_that_cannot_be_sent_records_nothing_and_says_so(store, monkeypatch):
    def boom(row, text):
        raise RuntimeError("store down")
    monkeypatch.setattr(G, "_send_card_question", boom)
    rid = _card(store)
    r = _answer(store, rid, option_n="4", answer_text="does it work?")
    assert r["ok"] is False and r["status"] == 502 and r["error"] == "question_not_sent"
    row = store.get(rid)
    assert row["status"] == "pending" and "asked" not in json.loads(row.get("evidence") or "{}")


def test_the_mail_is_a_machine_line_from_approval_loop_never_his_own_words_in_that_chat(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "ORCH_DIR", tmp_path)           # no operator_store name: the generic words
    row = {"id": "apr_00000000_1", "from_agent": "dev-demo", "question": MENU["question"], "menu": json.dumps(MENU)}
    body = G._card_question_body(row, QUESTION)
    assert body.startswith("[CARD QUESTION apr_00000000_1] On your card 'Refresh cadence for the sample audience?' "
                           "(still open), the operator asked: ")
    assert "retire it and post one that does" in body


def test_mail_he_may_read_names_him_from_the_operator_store(tmp_path, monkeypatch):
    """gm 2027-01-02: the operator is never "the operator" in anything he reads; the name comes from the operator_store
    name fact (the same file the API's callContext.operatorName reads)."""
    (tmp_path / "state" / "arturo").mkdir(parents=True)
    (tmp_path / "state" / "arturo" / "operator.json").write_text(json.dumps({"facts": {"name": {"value": "Dana"}}}))
    monkeypatch.setattr(G, "ORCH_DIR", tmp_path)
    row = {"id": "apr_00000000_1", "from_agent": "dev-demo", "question": MENU["question"], "menu": json.dumps(MENU)}
    assert "(still open), Dana asked: " in G._card_question_body(row, QUESTION)
    seen = {}

    class _Store:
        def send(self, **kw):
            seen.update(kw)
            return "msg_x"
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import msg_store
    monkeypatch.setattr(msg_store, "MessageStore", lambda *a, **k: _Store())     # never the live store
    G._send_card_question(row, QUESTION)
    assert seen["subject"].startswith("Dana asked about apr_00000000_1 (still open): ")


@pytest.mark.parametrize("text,want", [
    ("does it work?", True), ("does it work? ", True), ('"does it work?"', True), ("(does it work?)", True),
    ("really??", True), ("weekly", False), ("weekly.", False), ("", False), ("?", True),
    ("is it? weekly then", False)])
def test_the_question_test(text, want):
    assert G._is_question_words(text) is want


def test_an_agent_claiming_to_be_the_operator_never_sends_a_question(store, sent, monkeypatch):
    import answer_caller
    monkeypatch.setattr(answer_caller, "self_caller", lambda: answer_caller.Caller(("dev-demo",), False, "process"))
    rid = _card(store)
    r = _answer(store, rid, option_n="4", answer_text="does it work?")
    assert not r.get("asked") and sent == []
    # refused outright: the question is never recorded as the answer, and the card keeps waiting (r2)
    assert r["status"] == 403 and r["error"] == "agent_cannot_send" and not r.get("applied")
    assert store.get(rid)["status"] == "pending"


def test_a_spoken_write_in_relayed_by_friday_is_answered_as_before(store, sent):
    rid = _card(store)
    r = G.apply_answer(store, rid, "option", fire=False, surface="friday_voice", answered_by="operator",
                       option_n="4", answer_text="is that the daily one?")
    assert not r.get("asked") and sent == []


def test_a_reply_cards_write_in_is_an_edit_never_a_question(store, sent, monkeypatch):
    monkeypatch.setattr(G, "_is_reply_card", lambda row: True)
    rid = _card(store)
    r = _answer(store, rid, option_n="4", answer_text="can you make it shorter?")
    assert r["applied"] is True and sent == []


def test_a_card_no_longer_waiting_gets_no_question(store, sent):
    rid = _card(store)
    assert _answer(store, rid, option_n="1")["applied"] is True
    r = _answer(store, rid, option_n="4", answer_text="wait, does it work?")
    assert not r.get("asked") and r["applied"] is False and sent == []
