"""A card's person-job fields, job_id + prep_done (contract now-tray v1.6, person briefs step 4; scripts/card_job.py).

  J1  card_job: a job_id is "job_" + 1..64 of [A-Za-z0-9_-]; prep_done is one line of 1..300 characters and needs a
      job_id at filing; a stored value that fails either rule is served as null.
  J2  approval.py request --job-id / --prep-done: stored in evidence (job_id, prep_done), served top-level by the web
      feed row (approval.py _feed_row), null when absent.
  J3  the gateway: /pending-approvals carries them ONLY on a card that has them (the list stays byte-identical for
      every other row, test_attention_compat), /approvals/{id} and /history as null when absent.

Every test runs against a scratch data dir (ORCHESTRA_DIR) and a scratch approvals db (APPROVAL_DB_PATH).
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import card_job  # noqa: E402
from approval_schema import ApprovalStore  # noqa: E402
from test_card_link import _gw_call  # noqa: E402

SEAT = "seat-a"
JOB = "job_0123456789ab"
DONE = "Pulled 40 leads and drafted the note; nothing sent."


@pytest.fixture
def env(monkeypatch, tmp_path):
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    monkeypatch.setenv("ORCHESTRA_DIR", str(data))
    monkeypatch.delenv("ORCH_DIR", raising=False)
    db = data / "state" / "tasks.db"
    monkeypatch.setenv("APPROVAL_DB_PATH", str(db))
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    monkeypatch.setenv("NTFY_TOKEN_FILE", str(tmp_path / "no-such-token"))   # nothing can push
    store = ApprovalStore(db_path=str(db))
    store.migrate()
    return {"store": store, "db": db}


# ---- J1 ------------------------------------------------------------------------------------------------------------

def test_a_job_id_and_a_prep_done_are_taken_and_a_prep_done_is_one_line():
    assert card_job.from_args(JOB, "  Pulled 40 leads\n and drafted  ") == {"job_id": JOB,
                                                                          "prep_done": "Pulled 40 leads and drafted"}
    assert card_job.from_args(JOB, None) == {"job_id": JOB}
    assert card_job.from_args(None, None) == {}


@pytest.mark.parametrize("job,done,why", [
    ("0123456789ab", None, "--job-id"), ("job_", None, "--job-id"), ("job_a/b", None, "--job-id"),
    ("job_" + "a" * 65, None, "--job-id"), (None, DONE, "needs --job-id"), (JOB, "   ", "1..300"),
    (JOB, "x" * 301, "1..300"),
])
def test_a_bad_job_id_or_prep_done_is_refused(job, done, why):
    with pytest.raises(card_job.JobError, match=why.replace(".", r"\.")):
        card_job.from_args(job, done)


@pytest.mark.parametrize("bad", ["a\u202eb", "a\u200bb", "a\ufeffb", "a\x1cb", "a\x85b", "a\u2028b", "a\x00b"])
def test_invisible_format_control_and_separator_characters_are_refused(bad):
    """As api/src/lib/cardJob.ts (cardLink's CONTROL set): str.split() and JS's \\s differ only on such characters."""
    assert card_job.served_prep_done(bad) is None
    with pytest.raises(card_job.JobError):
        card_job.from_args(JOB, bad)


def test_a_stored_value_that_fails_is_served_as_null():
    assert card_job.row_job({"evidence": json.dumps({"job_id": JOB, "prep_done": DONE})}) == (JOB, DONE)
    assert card_job.row_job({"evidence": {"job_id": "nope", "prep_done": "x" * 301}}) == (None, None)
    assert card_job.row_job({"evidence": {"job_id": 5, "prep_done": ["a"]}}) == (None, None)
    assert card_job.row_job({"evidence": "not json"}) == (None, None)
    assert card_job.row_job({"evidence": None}) == (None, None) and card_job.row_job({}) == (None, None)


# ---- J2 ------------------------------------------------------------------------------------------------------------

def _request(env, monkeypatch, capsys, *args):
    import approval as A
    monkeypatch.setattr(A, "_store", lambda: env["store"])
    monkeypatch.setattr(A, "notify", lambda rid, store=None: None)
    rc = A.main(["request", *args])
    out = capsys.readouterr()
    return rc, (out.out.strip().splitlines() or [""])[-1], out.err


def test_request_stores_job_id_and_prep_done_in_evidence_and_the_feed_serves_them_top_level(env, monkeypatch, capsys):
    import approval as A
    rc, rid, _ = _request(env, monkeypatch, capsys, "Send the lead pack?", "--from", SEAT, "--worker-kind", "pane",
                          "--job-id", JOB, "--prep-done", DONE)
    assert rc == 0 and rid.startswith("apr_")
    row = env["store"].get(rid)
    assert json.loads(row["evidence"]) == {"job_id": JOB, "prep_done": DONE}
    feed = A._feed_row(row)
    assert feed["job_id"] == JOB and feed["prep_done"] == DONE


def test_request_keeps_a_link_beside_the_job(env, monkeypatch, capsys):
    rc, rid, _ = _request(env, monkeypatch, capsys, "Open it?", "--from", SEAT, "--worker-kind", "pane",
                          "--job-id", JOB, "--link-url", "https://example.com/help")
    assert rc == 0
    ev = json.loads(env["store"].get(rid)["evidence"])
    assert ev["job_id"] == JOB and ev["link"]["url"] == "https://example.com/help" and "prep_done" not in ev


@pytest.mark.parametrize("extra", [["--job-id", "nope"], ["--prep-done", DONE], ["--job-id", JOB, "--prep-done", ""]])
def test_request_refuses_a_bad_job_and_files_nothing(env, monkeypatch, capsys, extra):
    rc, _, err = _request(env, monkeypatch, capsys, "Send it?", "--from", SEAT, "--worker-kind", "pane", *extra)
    assert rc == 2 and "bad job" in err
    assert env["store"].pending_to_notify() == []


def test_a_card_with_no_job_serves_job_id_and_prep_done_null(env):
    import approval as A
    rid = env["store"].create(from_agent=SEAT, question="Ship it?", worker_kind="pane")
    feed = A._feed_row(env["store"].get(rid))
    assert feed["job_id"] is None and feed["prep_done"] is None


# ---- J3 ------------------------------------------------------------------------------------------------------------

def test_the_pending_list_carries_them_only_on_a_card_that_has_them(env, monkeypatch):
    job = env["store"].create(from_agent=SEAT, question="Send the pack?", worker_kind="pane",
                              evidence={"job_id": JOB, "prep_done": DONE})
    half = env["store"].create(from_agent=SEAT, question="Send the other?", worker_kind="pane",
                               evidence={"job_id": "job_abcdef012345"})
    plain = env["store"].create(from_agent=SEAT, question="Ship it?", worker_kind="pane")
    st, body = _gw_call(monkeypatch, env, "GET", "/pending-approvals")
    rows = {r["id"]: r for r in body["pending"]}
    assert st == 200 and rows[job]["job_id"] == JOB and rows[job]["prep_done"] == DONE
    assert rows[half]["job_id"] == "job_abcdef012345" and "prep_done" not in rows[half]
    assert "job_id" not in rows[plain] and "prep_done" not in rows[plain]


def test_the_detail_and_history_carry_them_and_null_when_absent(env, monkeypatch):
    job = env["store"].create(from_agent=SEAT, question="Send the pack?", worker_kind="pane",
                              evidence={"job_id": JOB, "prep_done": DONE})
    plain = env["store"].create(from_agent=SEAT, question="Ship it?", worker_kind="pane")
    st, body = _gw_call(monkeypatch, env, "GET", f"/approvals/{job}")
    assert st == 200 and body["approval"]["job_id"] == JOB and body["approval"]["prep_done"] == DONE
    st, body = _gw_call(monkeypatch, env, "GET", f"/approvals/{plain}")
    assert body["approval"]["job_id"] is None and body["approval"]["prep_done"] is None
    for rid in (job, plain):
        env["store"].record_answer(rid, "approve", None)
    st, body = _gw_call(monkeypatch, env, "GET", "/history")
    rows = {r["id"]: r for r in body["history"]}
    assert rows[job]["job_id"] == JOB and rows[job]["prep_done"] == DONE
    assert rows[plain]["job_id"] is None and rows[plain]["prep_done"] is None


def test_the_gateway_serves_a_bad_stored_job_as_absent(env, monkeypatch):
    rid = env["store"].create(from_agent=SEAT, question="Send it?", worker_kind="pane",
                              evidence={"job_id": "../x", "prep_done": "x" * 400})
    st, body = _gw_call(monkeypatch, env, "GET", "/pending-approvals")
    row = next(r for r in body["pending"] if r["id"] == rid)
    assert "job_id" not in row and "prep_done" not in row
    st, body = _gw_call(monkeypatch, env, "GET", f"/approvals/{rid}")
    assert body["approval"]["job_id"] is None and body["approval"]["prep_done"] is None
