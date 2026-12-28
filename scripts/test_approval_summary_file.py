"""`approval.py --summary-file`: a card's summary can come from a file or stdin, never argv.

A seat that quotes a private message in a card's --summary puts that text in argv, where `ps` and the
process snapshot capture it. --summary-file PATH ('-' = stdin) carries the same text without argv.
--summary keeps working; giving both, or a missing / empty file, refuses before any card is filed.

Hermetic: APPROVAL_DB_PATH, ORCHESTRA_DIR and OUTWARD_LEDGER_PATH all point into tmp_path; ntfy fenced.
"""
import json
import os
import re
import sqlite3
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CLI = os.path.join(HERE, "approval.py")
PRIVATE = "The client wrote: **meet at 4**, bring the deck\n\nsecond paragraph"


@pytest.fixture()
def env(tmp_path):
    e = dict(os.environ)
    e["APPROVAL_DB_PATH"] = str(tmp_path / "approvals.db")
    e["ORCHESTRA_DIR"] = str(tmp_path / "orch")
    e["OUTWARD_LEDGER_PATH"] = str(tmp_path / "outward-actions.db")
    e["NTFY_TOKEN_FILE"] = str(tmp_path / "NO_SUCH_TOKEN")
    e["WATCH_GATEWAY_URL"] = "http://127.0.0.1:9"
    e["HOME"] = str(tmp_path / "home")
    os.makedirs(e["HOME"])
    e["APPROVAL_DDL_ARMED"] = "m20260825_human_task"
    e.pop("TMUX_PANE", None)
    e.pop("TMUX", None)
    return e


@pytest.fixture()
def summary_file(tmp_path):
    p = tmp_path / "summary.md"
    p.write_text(PRIVATE + "\n", encoding="utf-8")   # a heredoc's trailing newline is dropped
    return str(p)


def _run(env, *args, stdin=None):
    if isinstance(stdin, bytes):
        p = subprocess.run([sys.executable, CLI, *args], capture_output=True, env=env, cwd=HERE,
                           input=stdin, timeout=90)
        p.stdout, p.stderr = p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
        return p
    return subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True, env=env, cwd=HERE,
                          input=stdin, timeout=90)


def _rid(p):
    assert p.returncode == 0, p.stderr
    m = re.search(r"(apr|qnr)_[0-9a-f]{8}_\d+", p.stdout)
    assert m, p.stdout
    return m.group(0)


def _summary(env, rid):
    table = "questionnaires" if rid.startswith("qnr_") else "approval_requests"
    with sqlite3.connect(env["APPROVAL_DB_PATH"]) as c:
        return c.execute(f"SELECT summary FROM {table} WHERE id=?", (rid,)).fetchone()[0]


def test_request_reads_the_summary_from_a_file(env, summary_file):
    rid = _rid(_run(env, "request", "Reply to the client?", "--from", "intake-dev", "--worker-kind", "pane",
                    "--summary-file", summary_file))
    assert _summary(env, rid) == PRIVATE


def test_request_reads_the_summary_from_stdin(env):
    rid = _rid(_run(env, "request", "Reply to the client?", "--from", "intake-dev", "--worker-kind", "pane",
                    "--summary-file", "-", stdin=PRIVATE + "\r\n"))
    assert _summary(env, rid) == PRIVATE


def test_a_leading_bom_is_not_part_of_the_summary(env, tmp_path):
    f = tmp_path / "bom.md"
    f.write_bytes(b"\xef\xbb\xbf" + PRIVATE.encode("utf-8"))
    rid = _rid(_run(env, "request", "Reply to the client?", "--from", "intake-dev", "--worker-kind", "pane",
                    "--summary-file", str(f)))
    assert _summary(env, rid) == PRIVATE


def test_delegation_stamp_still_heads_a_file_summary(env, summary_file):
    rid = _rid(_run(env, "request", "Reply to the client?", "--from", "intake-dev", "--worker-kind", "pane",
                    "--summary-file", summary_file, "--delegated-by", "postcall-dev"))
    s = _summary(env, rid)
    assert "postcall-dev" in s.split("\n\n", 1)[0] and s.endswith(PRIVATE)


def test_questionnaire_reads_the_summary_from_a_file(env, summary_file):
    qs = json.dumps([{"prompt": "Which one?", "kind": "free_text"}])
    rid = _rid(_run(env, "questionnaire", "--from", "intake-dev", "--title", "Client intake",
                    "--questions-json", qs, "--summary-file", summary_file))
    assert _summary(env, rid) == PRIVATE


def test_human_task_and_complete_read_the_summary_from_a_file(env, summary_file):
    ht = _rid(_run(env, "human-task", "--from", "intake-dev", "--task", "Call the client back", "--op-key", "k-sf",
                   "--summary-file", summary_file))
    assert _summary(env, ht) == PRIVATE
    done = _rid(_run(env, "complete", "Client reply sent", "--from", "intake-dev", "--summary-file", summary_file))
    assert _summary(env, done) == PRIVATE


def test_patch_reads_the_summary_from_a_file(env, summary_file):
    ht = _rid(_run(env, "human-task", "--from", "intake-dev", "--task", "Call the client back", "--op-key", "k-sp",
                   "--summary", "old"))
    p = _run(env, "patch", "--id", ht, "--from", "intake-dev", "--summary-file", summary_file)
    assert p.returncode == 0, p.stderr
    assert _summary(env, ht) == PRIVATE


def test_plain_summary_still_works(env):
    rid = _rid(_run(env, "request", "Ship it?", "--from", "intake-dev", "--worker-kind", "pane",
                    "--summary", "short and public"))
    assert _summary(env, rid) == "short and public"


@pytest.mark.parametrize("make", ["both", "missing", "empty", "blank", "not_utf8", "stdin_not_utf8_c_locale"])
def test_a_bad_summary_file_refuses_before_any_write(env, summary_file, tmp_path, make):
    extra, stdin = ["--summary-file", summary_file], None
    if make == "both":
        extra += ["--summary", "also this"]
    elif make == "missing":
        extra = ["--summary-file", str(tmp_path / "nope.md")]
    elif make in ("empty", "blank", "not_utf8"):
        bad = tmp_path / f"{make}.md"
        bad.write_bytes({"empty": b"", "blank": b"  \n\n", "not_utf8": b"\xff\xfe caf\xe9"}[make])
        extra = ["--summary-file", str(bad)]
    elif make == "stdin_not_utf8_c_locale":
        # under a C locale Python's own stdin decoder would pass these bytes through as surrogates
        env = dict(env, LC_ALL="C", LANG="C", PYTHONUTF8="0")
        extra, stdin = ["--summary-file", "-"], b"The client wrote: caf\xe9"
    p = _run(env, "request", "Reply to the client?", "--from", "intake-dev", "--worker-kind", "pane", *extra,
             stdin=stdin)
    assert p.returncode == 2, (p.returncode, p.stdout, p.stderr)
    assert "--summary" in p.stderr
    # refused before the ledger sweep and the store: neither database was even created
    assert not os.path.exists(env["APPROVAL_DB_PATH"]) and not os.path.exists(env["OUTWARD_LEDGER_PATH"])
    assert "client wrote" not in (p.stdout + p.stderr)
