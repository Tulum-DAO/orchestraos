"""A card chip opens a card by the SHORT id agents write in chat (Shaw order 2026-12-03, gm msg_d2959ffb): the
gateway's GET /approvals/{id} and GET /questionnaires/{id} take apr_/qnr_ + the 8-hex head of the full id, in any
state, answer with the FULL id, and say 409 with the ids when more than one card has that head.

Run: python3 -m pytest -q scripts/test_card_short_id.py
"""
import asyncio
import json
import os
import sqlite3

import pytest

from approval_schema import ApprovalStore, RETIRE_MIGRATION
from questionnaire_schema import QuestionnaireStore


@pytest.fixture
def db(tmp_path, monkeypatch):
    h = tmp_path / "home"; (h / "runtime").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("APPROVAL_DDL_ARMED", RETIRE_MIGRATION)
    monkeypatch.setenv("NTFY_TOKEN_FILE", "/nonexistent/ntfy-token-for-tests")
    monkeypatch.setenv("ANSWER_TELEMETRY_PATH", str(tmp_path / "answer-telemetry.jsonl"))
    path = str(tmp_path / "tasks.db")
    ApprovalStore(db_path=path).migrate(); QuestionnaireStore(db_path=path).migrate()
    return path


@pytest.fixture
def G(db, monkeypatch):
    import watch_gateway as G
    monkeypatch.setattr(G, "ApprovalStore", lambda: ApprovalStore(db_path=db))
    monkeypatch.setattr(G, "QuestionnaireStore", lambda: QuestionnaireStore(db_path=db))
    monkeypatch.setattr(G, "gateway_token", lambda: "tok")
    return G


class R:
    def __init__(self, cid):
        self.headers = {"Authorization": "Bearer tok"}; self.query = {}; self.match_info = {"id": cid}
        self.method = "GET"; self.path = "/approvals/" + cid; self.remote = "127.0.0.1"


def call(handler, cid):
    resp = asyncio.run(handler(R(cid)))
    return resp.status, json.loads(resp.text)


def card(db):
    return ApprovalStore(db_path=db).create(from_agent="builder", question="Ship the thing?", worker_kind="pane")


def qnr(db):
    return QuestionnaireStore(db_path=db).create(from_agent="builder", title="Three questions", summary="s",
                                                 questions=[{"prompt": "A?", "kind": "menu",
                                                             "menu": {"options": ["x", "y"]}}])


def rename(db, table, old, new):
    c = sqlite3.connect(db); c.execute(f"UPDATE {table} SET id = ? WHERE id = ?", (new, old)); c.commit(); c.close()


def short(full):
    return full[:12]


def test_card_ids_have_the_short_shape():
    """The short form is the 8-hex head; if ids stop looking like this the chip's lookup finds nothing."""
    import watch_gateway as G
    assert G._SHORT_CARD_ID.match("apr_539091a7") and G._SHORT_CARD_ID.match("qnr_00bae6d6")
    for bad in ("apr_539091a7_93834637", "apr_539091A7", "apr_53909", "apr_*", "xyz_539091a7"):
        assert not G._SHORT_CARD_ID.match(bad), bad


def test_short_id_opens_a_waiting_card_with_its_full_id(G, db):
    rid = card(db)
    assert short(rid) != rid and G._SHORT_CARD_ID.match(short(rid)), rid
    status, body = call(G.handle_approval_detail, short(rid))
    assert status == 200, body
    assert body["approval"]["id"] == rid and body["approval"]["status"] == "pending"


def test_short_id_opens_a_card_in_any_state(G, db):
    rid = card(db)
    assert ApprovalStore(db_path=db).retire(rid, "builder", "obsolete")[0]
    status, body = call(G.handle_approval_detail, short(rid))
    assert status == 200, body
    assert body["approval"]["id"] == rid and body["approval"]["status"] == "retired"


def test_full_id_still_opens_the_card(G, db):
    rid = card(db)
    status, body = call(G.handle_approval_detail, rid)
    assert status == 200 and body["approval"]["id"] == rid


def test_unknown_short_id_is_404(G, db):
    card(db)
    assert call(G.handle_approval_detail, "apr_00000000")[0] == 404
    assert call(G.handle_approval_detail, "apr_ZZZZZZZZ")[0] == 404


def test_two_cards_with_one_head_is_409_naming_both(G, db):
    a, b = card(db), card(db)
    rename(db, "approval_requests", a, "apr_abcdef01_1"); rename(db, "approval_requests", b, "apr_abcdef01_2")
    status, body = call(G.handle_approval_detail, "apr_abcdef01")
    assert status == 409, body
    assert body["ids"] == ["apr_abcdef01_1", "apr_abcdef01_2"]
    assert call(G.handle_approval_detail, "apr_abcdef01_2")[1]["approval"]["id"] == "apr_abcdef01_2"


def test_a_head_is_not_a_prefix_of_a_longer_head(G, db):
    """apr_abcdef01 must not match apr_abcdef012_...: the head ends at its underscore."""
    a = card(db)
    rename(db, "approval_requests", a, "apr_abcdef012_1")
    assert call(G.handle_approval_detail, "apr_abcdef01")[0] == 404


def test_short_id_opens_a_questionnaire_with_its_full_id(G, db):
    q = qnr(db)
    assert G._SHORT_CARD_ID.match(short(q)), q
    status, body = call(G.handle_questionnaire_detail, short(q))
    assert status == 200, body
    assert body["questionnaire"]["id"] == q
    assert call(G.handle_questionnaire_detail, q)[1]["questionnaire"]["id"] == q
    assert call(G.handle_questionnaire_detail, "qnr_00000000")[0] == 404


def test_two_questionnaires_with_one_head_is_409(G, db):
    a, b = qnr(db), qnr(db)
    rename(db, "questionnaires", a, "qnr_abcdef01_1"); rename(db, "questionnaires", b, "qnr_abcdef01_2")
    status, body = call(G.handle_questionnaire_detail, "qnr_abcdef01")
    assert status == 409 and body["ids"] == ["qnr_abcdef01_1", "qnr_abcdef01_2"], body


# The chip answers by the FULL id from the GET body, on the same paths the Approvals page uses (gm msg_5f067677).
# A second answer (a double tap, a chip opened twice) records nothing and resumes nobody a second time.

def test_chip_answer_path_approval_by_full_id_applies_once(G, db, monkeypatch):
    rid = card(db)
    full = call(G.handle_approval_detail, short(rid))[1]["approval"]["id"]
    store = ApprovalStore(db_path=db)
    first = G.apply_answer(store, full, "approve", fire=False, surface="web", answered_by="operator")
    assert first["ok"] and first["applied"], first
    second = G.apply_answer(store, full, "deny", fire=False, surface="web", answered_by="operator")
    assert second["ok"] and not second["applied"], second
    status, body = call(G.handle_approval_detail, short(rid))
    assert status == 200 and body["approval"]["answer"] == "approve", body["approval"]


def test_chip_answer_path_questionnaire_by_full_id_submits_once(G, db, monkeypatch):
    delivered = []
    monkeypatch.setattr(G.questionnaire_resume, "deliver", lambda row, store: delivered.append(row["id"]))
    q = qnr(db)
    full = call(G.handle_questionnaire_detail, short(q))[1]["questionnaire"]["id"]

    class P(R):
        def __init__(self, cid, body):
            super().__init__(cid); self.method = "POST"; self._body = body

        async def json(self):
            return self._body

    def submit():
        resp = asyncio.run(G.handle_questionnaire_submit(P(full, {"answers": {"1": {"answer_text": "blue"}}, "surface": "web"})))
        return resp.status, json.loads(resp.text)

    s1, b1 = submit()
    assert s1 == 200 and b1["applied"] is True and b1["id"] == q, b1
    s2, b2 = submit()
    assert not b2.get("applied"), b2
    assert delivered == [q], "the asking agent is resumed once"


def test_a_409_names_at_most_five_ids_and_says_when_there_are_more(G, db):
    for n in range(6):
        rename(db, "approval_requests", card(db), f"apr_abcdef01_{n}")
    status, body = call(G.handle_approval_detail, "apr_abcdef01")
    assert status == 409 and len(body["ids"]) == 5 and body["more"] is True, body
    rename(db, "approval_requests", "apr_abcdef01_5", "apr_99999999_5")
    status, body = call(G.handle_approval_detail, "apr_abcdef01")
    assert status == 409 and len(body["ids"]) == 5 and body["more"] is False, body
