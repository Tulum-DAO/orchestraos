"""Card text (call quotes included) never rides in a spawned approval.py argv: argv is world-readable
(ps, /proc/<pid>/cmdline) and the fleet's proc snapshot writes it to disk. A CLI that knows
--summary-file gets the summary on stdin; an older one still gets --summary."""
import pytest

from postcall import effects
from postcall.effects import Effect

QUOTE = "my private number is 4417, call me after the board meeting"
SUMMARY = f'Send the deck\nWho: Dana Reyes · Due: Fri 01 Jan\nThey said: "{QUOTE}"\nFrom: t · 00:12'


class _Done:
    def __init__(self, out):
        self.returncode, self.stdout, self.stderr = 0, out + "\n", ""


def _cli_file(tmp_path, knows_summary_file):
    p = tmp_path / ("approval_new.py" if knows_summary_file else "approval_old.py")
    p.write_text('p.add_argument("--summary-file")\n' if knows_summary_file else 'p.add_argument("--summary")\n')
    return str(p)


@pytest.fixture
def capture(monkeypatch):
    calls = []

    def fake_run(argv, *a, **kw):
        calls.append((list(argv), kw))
        return _Done("qnr_1" if argv[2] == "questionnaire" else "apr_1")
    monkeypatch.setattr(effects._subprocess, "run", fake_run)
    return calls


def _effects():
    item = {"text": "Send the deck", "counterpart": "Dana Reyes", "due_ts": None, "due_source": None,
            "quote": QUOTE, "call_title": "t", "citation": "00:12"}
    return [
        Effect("card:pocket:x:r0:p1", "card", {"title": "1 call", "summary": SUMMARY, "questions": []}),
        Effect("offer:obl_x", "offer", {"summary": SUMMARY, "options": ["Yes, do it", "Not now"],
                                        "question": "want an agent to send the deck?"}),
        Effect("task:cmt_x", "task", {"action": "take", "cmt": "cmt_x", "item": item}),
    ]


def _patch(live, monkeypatch):
    monkeypatch.setenv("POSTCALL_RESCHEDULE_PATCH", "1")
    monkeypatch.setattr(live, "_task_row", lambda cmt: "apr_1")
    monkeypatch.setattr(live, "_patch_evidence", lambda p: {"due_ts": "2027-01-01", "due_source": "Fri 01 Jan"})
    monkeypatch.setattr(live, "_ro", lambda *a: SUMMARY)
    return Effect("patch:cmt_x:1", "patch", {"cmt": "cmt_x"})


def test_no_card_cli_argv_carries_the_summary_or_a_quote(tmp_path, monkeypatch, capture):
    monkeypatch.setenv("POSTCALL_APPROVAL_CLI", _cli_file(tmp_path, True))
    live = effects.Live()
    for e in _effects() + [_patch(live, monkeypatch)]:
        live.send(e)
    assert [argv[2] for argv, _ in capture] == ["questionnaire", "request", "human-task", "patch"]
    for argv, kw in capture:
        assert not any("4417" in a or "board meeting" in a for a in argv), argv[2]
        assert "--summary" not in argv and argv[argv.index("--summary-file") + 1] == "-"
        assert "4417" in kw["input"]


def test_an_older_cli_without_summary_file_still_gets_summary(tmp_path, monkeypatch, capture):
    monkeypatch.setenv("POSTCALL_APPROVAL_CLI", _cli_file(tmp_path, False))
    live = effects.Live()
    for e in _effects():
        live.send(e)
    for argv, kw in capture:
        assert "--summary-file" not in argv and "4417" in argv[argv.index("--summary") + 1]
        assert "input" not in kw


def test_the_real_cli_stores_the_summary_it_read_from_stdin(tmp_path, request, monkeypatch):
    import os
    import sqlite3
    import sys
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    cli = os.path.join(repo, "scripts", "approval.py")
    request.node.postcall_allow_argv = [[sys.executable, cli]]
    monkeypatch.setenv("POSTCALL_APPROVAL_CLI", cli)
    live = effects.Live()
    offer, task = _effects()[1], _effects()[2]
    ids = [live.send(offer), live.send(task)]
    with sqlite3.connect(os.environ["APPROVAL_DB_PATH"]) as c:
        got = [c.execute("SELECT summary FROM approval_requests WHERE id=?", (i,)).fetchone()[0] for i in ids]
    assert got[0] == SUMMARY and QUOTE in got[1]


def test_a_blank_summary_keeps_summary_in_argv(tmp_path, monkeypatch, capture):
    monkeypatch.setenv("POSTCALL_APPROVAL_CLI", _cli_file(tmp_path, True))
    offer = _effects()[1]
    offer.payload["summary"] = ""
    effects.Live().send(offer)
    argv, kw = capture[0]
    assert argv[argv.index("--summary") + 1] == "" and "--summary-file" not in argv and "input" not in kw


def test_the_real_cli_files_a_blank_summary_card(request, monkeypatch):
    import os
    import sqlite3
    import sys
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    cli = os.path.join(repo, "scripts", "approval.py")
    request.node.postcall_allow_argv = [[sys.executable, cli]]
    monkeypatch.setenv("POSTCALL_APPROVAL_CLI", cli)
    offer = _effects()[1]
    offer.payload["summary"] = "\ufeff   \n"
    rid = effects.Live().send(offer)
    with sqlite3.connect(os.environ["APPROVAL_DB_PATH"]) as c:
        assert c.execute("SELECT count(*) FROM approval_requests WHERE id=?", (rid,)).fetchone()[0] == 1
