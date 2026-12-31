"""approval.py answer --chat-seat: a web answer starts the #988 card notice (card_chat_notice.py), detached, with the
chat seat and the answer's label inputs; an agent's own answer, a refused answer or a held card starts nothing.

Hermetic: APPROVAL_DB_PATH / ORCHESTRA_DIR / OUTWARD_LEDGER_PATH in tmp_path; APPROVAL_CARD_NOTICE_LOG records the
job's arguments instead of running it."""
import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CLI = os.path.join(HERE, "approval.py")


@pytest.fixture()
def env(tmp_path):
    e = dict(os.environ)
    e.update(APPROVAL_DB_PATH=str(tmp_path / "approvals.db"), ORCHESTRA_DIR=str(tmp_path / "orch"),
             OUTWARD_LEDGER_PATH=str(tmp_path / "outward.db"), NTFY_TOKEN_FILE=str(tmp_path / "NO_TOKEN"),
             WATCH_GATEWAY_URL="http://127.0.0.1:9", HOME=str(tmp_path / "home"),
             APPROVAL_CARD_NOTICE_LOG=str(tmp_path / "notice.log"))
    e.pop("TMUX_PANE", None)
    e.pop("TMUX", None)
    return e


def _run(env, *args):
    return subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True, env=env, cwd=HERE, timeout=90)


def _card(env, q="Merge #12?"):
    p = _run(env, "request", "--from", "planner", "--worker-kind", "pane", q)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip().splitlines()[-1]


def _notices(env):
    try:
        return [json.loads(l) for l in open(env["APPROVAL_CARD_NOTICE_LOG"])]
    except FileNotFoundError:
        return []


def test_a_web_answer_starts_the_notice_with_the_chat_seat(env):
    rid = _card(env)
    a = _run(env, "answer", "--id", rid, "--answer", "approve", "--surface", "web", "--answered-by", "operator",
             "--chat-seat", "gm")
    assert a.returncode == 0, a.stderr
    assert _notices(env) == [{"card_id": rid, "chat": "gm", "answer": "approve", "option_n": None, "text": False}]


def test_without_a_chat_seat_it_still_starts_for_the_seats_that_named_the_card(env):
    rid = _card(env)
    assert _run(env, "answer", "--id", rid, "--answer", "deny", "--text", "not now", "--surface", "chat",
                "--answered-by", "operator").returncode == 0
    assert _notices(env) == [{"card_id": rid, "chat": None, "answer": "deny", "option_n": None, "text": True}]


def test_an_agents_own_answer_or_a_refused_one_starts_nothing(env):
    rid = _card(env)
    assert _run(env, "answer", "--id", rid, "--answer", "approve", "--answered-by", "planner").returncode == 0
    gone = _run(env, "answer", "--id", "apr_00000000_1", "--answer", "approve", "--surface", "web",
                "--answered-by", "operator", "--chat-seat", "gm")
    assert not json.loads(gone.stdout.strip().splitlines()[-1]).get("applied")     # no such card: nothing applied
    assert _notices(env) == []


def test_the_child_skips_when_every_slot_is_busy_and_never_imports_the_gateway(tmp_path):
    """The detached job takes one of CARD_NOTICE_SLOTS slot locks first; with none free it logs and exits."""
    import fcntl
    import importlib.util
    spec = importlib.util.spec_from_file_location("approval_cli", CLI)
    A = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(A)
    slots = tmp_path / "slots"
    slots.mkdir()
    held = open(slots / "slot-0.lock", "w")
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        r = subprocess.run([sys.executable, "-c", A._CARD_NOTICE_CODE, str(tmp_path / "no-scripts-here"),
                            json.dumps({"card_id": "apr_1", "chat": None}), str(slots), "1"],
                           capture_output=True, text=True, timeout=60)
    finally:
        held.close()
    assert r.returncode == 0, r.stderr
    assert "skipped: every slot busy" in r.stderr
    assert "watch_gateway" not in r.stderr          # it never got as far as the import (the path is bogus anyway)
