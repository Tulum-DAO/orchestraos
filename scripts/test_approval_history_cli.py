"""`approval.py history --json`: the answered-card history the web dashboard reads (the same ledger the phone's
GET /history reads through watch_gateway.handle_history).

The web API reaches approval_requests only by shelling approval.py (api/src/routes/_canonical-approvals.ts), so the
history feed is a subcommand here, not a second reader. Rows have the `pending --json` shape plus the answer fields;
the paired device shows by its label only, never its id. Submitted/discarded questionnaires join as kind
'questionnaire' pseudo-rows, exactly as the gateway's /history merges them.

Hermetic: APPROVAL_DB_PATH, ORCHESTRA_DIR, OUTWARD_LEDGER_PATH and HOME all point into tmp_path; ntfy fenced.
Timestamps are set by SQL on the scratch DB so the order under test is fixed.
"""
import json
import os
import sqlite3
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CLI = os.path.join(HERE, "approval.py")
sys.path.insert(0, HERE)

ARMED = "m20260825_answer_attribution,m20260825_human_task,m20261005_answer_device,m20261010_card_retire"

T1 = "2026-12-01T10:00:00+00:00"
T2 = "2026-12-02T10:00:00+00:00"
T2Q = "2026-12-02T12:00:00+00:00"
T3 = "2026-12-03T10:00:00+00:00"
T4 = "2026-12-04T10:00:00.250000+00:00"
T5 = "2026-12-05T10:00:00+00:00"
T6 = "2026-12-06T10:00:00+00:00"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    e = dict(os.environ)
    e["APPROVAL_DB_PATH"] = str(tmp_path / "tasks.db")
    e["ORCHESTRA_DIR"] = e["ORCH_DIR"] = str(tmp_path / "orch")
    e["OUTWARD_LEDGER_PATH"] = str(tmp_path / "outward-actions.db")
    e["NTFY_TOKEN_FILE"] = str(tmp_path / "NO_SUCH_TOKEN")
    e["WATCH_GATEWAY_URL"] = "http://127.0.0.1:9"
    e["HOME"] = str(tmp_path / "home")
    e["APPROVAL_DDL_ARMED"] = ARMED
    e.pop("TMUX_PANE", None)
    e.pop("TMUX", None)
    # the in-process seeding below arms the same columns the CLI child sees
    for k in ("APPROVAL_DB_PATH", "ORCHESTRA_DIR", "ORCH_DIR", "OUTWARD_LEDGER_PATH", "HOME", "APPROVAL_DDL_ARMED"):
        monkeypatch.setenv(k, e[k])
    os.makedirs(e["HOME"], exist_ok=True)
    return e


def _sql(db, sql, args=()):
    c = sqlite3.connect(db)
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


@pytest.fixture()
def ledger(env):
    """One pending card, five ended cards across two agents, two ended questionnaires."""
    from approval_schema import ApprovalStore
    from questionnaire_schema import QuestionnaireStore
    db = env["APPROVAL_DB_PATH"]
    s = ApprovalStore(db)
    s.migrate()
    q = QuestionnaireStore(db_path=db)
    q.migrate()
    ids = {}
    ids["pending"] = s.create(from_agent="alpha", question="still waiting?", worker_kind="node", op_key="k-p")
    ids["approve"] = s.create(from_agent="alpha", question="ship the build?", worker_kind="node", op_key="k-a",
                              summary="Decide by: Sat Dec 5, 12:00 PM ET · If no answer: it waits")
    ids["deny"] = s.create(from_agent="alpha", question="drop the table?", worker_kind="node", op_key="k-d")
    ids["menu"] = s.create(from_agent="beta", question="which way?", worker_kind="node", op_key="k-m", kind="menu",
                           options=["Ship it", "Hold"],
                           menu={"question": "which way?", "options": [{"n": "1", "label": "Ship it"},
                                                                       {"n": "2", "label": "Hold"}]})
    ids["disc"] = s.create(from_agent="beta", question="tidy the logs?", worker_kind="node", op_key="k-x")
    ids["retired"] = s.create(from_agent="alpha", question="old ask?", worker_kind="node", op_key="k-r")
    sets = {
        "approve": ("status='answered', answer='approve', answered_at=?, answer_surface='phone', "
                    "answered_by='operator', answer_device='dev-0123456789:Test Phone'", [T1]),
        "deny": ("status='resumed', answer='deny', answer_text='not now', answered_at=?, answer_surface='web', "
                 "answered_by='operator', answer_device='devBAREID999'", [T2]),
        "menu": ("status='answered', answer='option', option_n='2', answered_at=?, answer_surface='watch', "
                 "answered_by='operator'", [T3]),
        "disc": ("status='discarded', answered_at=?, discarded_at=?, answer_surface='web', answered_by='operator'",
                 [T4, T4]),
        "retired": ("status='retired', retired_at=?, retired_by='gm', retire_reason='superseded'", [T5]),
    }
    for k, (sql, args) in sets.items():
        _sql(db, f"UPDATE approval_requests SET {sql} WHERE id=?", args + [ids[k]])
    ids["q_sub"] = q.create(from_agent="alpha", title="Retreat intake", op_key="q-s",
                            questions=[{"prompt": "Dates?", "kind": "free_text"}])
    ids["q_disc"] = q.create(from_agent="beta", title="Old survey", op_key="q-d",
                             questions=[{"prompt": "Ok?", "kind": "free_text"}])
    _sql(db, "UPDATE questionnaires SET status='submitted', submitted_at=? WHERE id=?", [T2Q, ids["q_sub"]])
    _sql(db, "UPDATE questionnaires SET status='discarded', discarded_at=? WHERE id=?", [T6, ids["q_disc"]])
    return ids


def _cli(env, *args, ok=True):
    p = subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True, env=env, cwd=HERE, timeout=90)
    if ok:
        assert p.returncode == 0, p.stderr
    return p


def _history(env, *flags):
    return json.loads(_cli(env, "history", "--json", *flags).stdout)


def _ended(r):
    return r.get("answered_at") or r.get("discarded_at") or r.get("retired_at") or r.get("created_at")


def test_newest_first_with_questionnaires_and_no_pending(env, ledger):
    rows = _history(env)
    assert [r["id"] for r in rows] == [ledger[k] for k in
                                       ("q_disc", "retired", "disc", "menu", "q_sub", "deny", "approve")]
    assert ledger["pending"] not in {r["id"] for r in rows}
    q = next(r for r in rows if r["id"] == ledger["q_sub"])
    assert q["kind"] == "questionnaire" and q["question"] == "Retreat intake" and q["options"] == []
    assert q["answered_at"] == T2Q and q["questionnaire"]["question_count"] == 1
    qd = next(r for r in rows if r["id"] == ledger["q_disc"])
    assert qd["status"] == "discarded" and qd["answered_at"] == T6


def test_rows_carry_the_pending_shape_plus_the_answer(env, ledger):
    from approval_schema import ApprovalStore
    s = ApprovalStore(env["APPROVAL_DB_PATH"])
    pend = json.loads(_cli(env, "pending", "--json").stdout)
    assert pend, "fixture has a pending row"
    rows = {r["id"]: r for r in _history(env)}
    extra = {"answered_at", "discarded_at", "retired_at", "answer", "answer_text", "option_n", "answer_surface",
             "answered_by", "answer_device"}
    for rid in (ledger["approve"], ledger["menu"], ledger["q_sub"]):
        assert set(pend[0]) | extra <= set(rows[rid]), rid
    m = rows[ledger["menu"]]
    assert m["options"] == ["Ship it", "Hold"]                       # decoded, as pending --json does
    assert m["menu"]["options"][1] == {"n": "2", "label": "Hold", "input_kind": "direct"}
    assert m["answer"] == "option" and m["option_n"] == "2" and m["answer_surface"] == "watch"
    a = rows[ledger["approve"]]
    assert a["answer"] == "approve" and a["answered_by"] == "operator" and a["answered_at"] == T1
    assert a["summary"].startswith("Decide by: ")
    r = rows[ledger["retired"]]
    assert r["status"] == "retired" and r["retired_at"] == T5
    assert r["retired"] == {"by": "gm", "reason": "superseded", "superseded_by": None, "at": T5}
    assert s.get(ledger["approve"])["status"] == "answered"         # read-only: nothing moved


def test_device_label_only_never_the_paired_device_id(env, ledger):
    out = _cli(env, "history", "--json").stdout
    assert "dev-0123456789" not in out and "devBAREID999" not in out
    rows = {r["id"]: r for r in json.loads(out)}
    assert rows[ledger["approve"]]["answer_device"] == "Test Phone"
    assert rows[ledger["deny"]]["answer_device"] is None              # a bare id (no label) shows nothing
    assert rows[ledger["menu"]]["answer_device"] is None


def test_limit(env, ledger):
    assert [r["id"] for r in _history(env, "--limit", "2")] == [ledger["q_disc"], ledger["retired"]]
    assert len(_history(env, "--limit", "200")) == 7
    for bad in ("0", "201", "x"):
        assert _cli(env, "history", "--json", "--limit", bad, ok=False).returncode != 0


def test_before_is_exclusive_and_since_inclusive(env, ledger):
    assert [r["id"] for r in _history(env, "--before", T3)] == [ledger[k] for k in ("q_sub", "deny", "approve")]
    assert [r["id"] for r in _history(env, "--since", T3)] == [ledger[k] for k in
                                                               ("q_disc", "retired", "disc", "menu")]
    assert [r["id"] for r in _history(env, "--since", T2, "--before", T4)] == [ledger[k] for k in
                                                                               ("menu", "q_sub", "deny")]
    # any ISO spelling of the same instant (Z, another offset) means the same instant
    assert [r["id"] for r in _history(env, "--before", "2026-12-03T05:00:00-05:00")] == \
        [r["id"] for r in _history(env, "--before", "2026-12-03T10:00:00Z")] == \
        [ledger[k] for k in ("q_sub", "deny", "approve")]
    assert _cli(env, "history", "--json", "--before", "yesterday", ok=False).returncode != 0


def test_paging_by_the_last_rows_end_walks_every_row_once(env, ledger):
    seen, before = [], None
    for _ in range(10):
        page = _history(env, "--limit", "2", *(["--before", before] if before else []))
        seen += [r["id"] for r in page]
        if len(page) < 2:
            break
        before = _ended(page[-1])
    assert seen == [r["id"] for r in _history(env)]


def test_agent_filter(env, ledger):
    assert [r["id"] for r in _history(env, "--agent", "alpha")] == [ledger[k] for k in
                                                                    ("retired", "q_sub", "deny", "approve")]
    assert [r["id"] for r in _history(env, "--agent", "beta", "--limit", "1")] == [ledger["q_disc"]]
    assert _history(env, "--agent", "nobody") == []


def test_history_never_imports_the_gateway(env, ledger):
    probe = ("import sys, io; sys.path.insert(0, %r); import approval; out = io.StringIO(); real = sys.stdout;"
             "sys.stdout = out; rc = approval.main(['history', '--json']); sys.stdout = real;"
             "print(rc, 'watch_gateway' in sys.modules)") % HERE
    p = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=env, cwd=HERE, timeout=90)
    assert p.returncode == 0, p.stderr
    assert p.stdout.split()[-2:] == ["0", "False"]


def test_store_history_default_is_unchanged_for_the_gateway(env, ledger):
    """watch_gateway.handle_history calls store.history(limit): the new keywords default to off."""
    from approval_schema import ApprovalStore
    s = ApprovalStore(env["APPROVAL_DB_PATH"])
    base = s.history(50)
    assert base == s.history(50, before=None, since=None)
    assert [r["id"] for r in base] == [ledger[k] for k in ("retired", "disc", "menu", "deny", "approve")]
    assert s.history(2) == base[:2]
    assert s.history(50, agents=["beta"]) == [r for r in base if r["from_agent"] == "beta"]
    # the keywords filter on the same ended stamp the ORDER BY uses, before the LIMIT
    assert [r["id"] for r in s.history(1, before=T4)] == [ledger["menu"]]
    assert [r["id"] for r in s.history(50, since=T4)] == [ledger["retired"], ledger["disc"]]


# --- keyset paging by (ended, id) ---------------------------------------------------------------------------------
TIE = "2026-12-08T10:00:00+00:00"


@pytest.fixture()
def ties(env):
    """Three approvals and two questionnaires that all ended on ONE stamp, plus one earlier approval."""
    from approval_schema import ApprovalStore
    from questionnaire_schema import QuestionnaireStore
    db = env["APPROVAL_DB_PATH"]
    s = ApprovalStore(db); s.migrate()
    q = QuestionnaireStore(db_path=db); q.migrate()
    apr = [s.create(from_agent="gamma", question=f"tie {n}?", worker_kind="node", op_key=f"k-t{n}") for n in range(3)]
    early = s.create(from_agent="gamma", question="earlier?", worker_kind="node", op_key="k-early")
    qnr = [q.create(from_agent="gamma", title=f"tie survey {n}", op_key=f"q-t{n}",
                    questions=[{"prompt": "x?", "kind": "free_text"}]) for n in range(2)]
    for rid in apr:
        _sql(db, "UPDATE approval_requests SET status='answered', answer='approve', answered_at=? WHERE id=?", [TIE, rid])
    _sql(db, "UPDATE approval_requests SET status='answered', answer='deny', answered_at=? WHERE id=?", [T1, early])
    for qid in qnr:
        _sql(db, "UPDATE questionnaires SET status='submitted', submitted_at=? WHERE id=?", [TIE, qid])
    return {"apr": apr, "qnr": qnr, "early": early}


def _walk(fetch, n):
    seen, cur = [], None
    for _ in range(20):
        page = fetch(n, cur)
        seen += [r["id"] for r in page]
        if len(page) < n:
            return seen
        cur = (_ended(page[-1]), page[-1]["id"])
    raise AssertionError("did not finish")


def test_cli_pages_split_inside_a_tie_lose_nothing(env, ties):
    want = sorted(ties["apr"] + ties["qnr"], reverse=True) + [ties["early"]]   # one stamp: by id, descending
    assert [r["id"] for r in _history(env)] == want
    for n in (1, 2, 4):
        got = _walk(lambda k, cur: _history(env, "--limit", str(k),
                                            *(["--before", cur[0], "--before-id", cur[1]] if cur else [])), n)
        assert got == want, n


def test_store_cursor_inside_a_tie_for_approvals_and_questionnaires(env, ties):
    from approval_schema import ApprovalStore
    from questionnaire_schema import QuestionnaireStore
    s = ApprovalStore(env["APPROVAL_DB_PATH"])
    q = QuestionnaireStore(db_path=env["APPROVAL_DB_PATH"])
    apr = sorted(ties["apr"], reverse=True) + [ties["early"]]
    assert [r["id"] for r in s.history(50)] == apr
    got = _walk(lambda k, cur: s.history(k, **({"before": cur[0], "before_id": cur[1]} if cur else {})), 1)
    assert got == apr
    qnr = sorted(ties["qnr"], reverse=True)
    assert [r["id"] for r in q.history(50)] == qnr
    first = q.history(1)
    assert [r["id"] for r in first] == qnr[:1]
    assert [r["id"] for r in q.history(1, before=TIE, before_id=first[0]["id"])] == qnr[1:]
    # `before` alone keeps today's strict < : the whole tie is behind it
    assert [r["id"] for r in s.history(50, before=TIE)] == [ties["early"]]
    assert q.history(50, before=TIE) == []


def test_before_id_needs_before(env, ties):
    assert _cli(env, "history", "--json", "--before-id", ties["apr"][0], ok=False).returncode != 0
    from approval_schema import ApprovalStore
    with pytest.raises(ValueError):
        ApprovalStore(env["APPROVAL_DB_PATH"]).history(5, before_id=ties["apr"][0])
