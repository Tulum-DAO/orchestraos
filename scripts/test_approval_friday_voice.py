"""A person's spoken answer relayed by the register peer (friday): `approval.py answer --surface friday_voice --quote`.

The quote rides on the card's history line in the SAME update as the answer (no new column: every column is a gated
migration), `approval.py get` reads it back as answer_quote, and the CLI refuses a voice answer without the person's
words, a quote on any other surface, and a voice answer that does not name the operator."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import approval_schema as AS  # noqa: E402
from approval_schema import ApprovalStore  # noqa: E402

CLI = str(HERE / "approval.py")


@pytest.fixture
def data(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def store(data):
    s = ApprovalStore(db_path=str(data / "state" / "tasks.db"))
    s.migrate()
    return s


def _env(data):
    env = {k: v for k, v in os.environ.items() if k != "ORCHESTRA_AGENT_ID"}
    env.update(APPROVAL_DB_PATH=str(data / "state" / "tasks.db"), ORCHESTRA_DIR=str(data), ORCH_DIR=str(data),
               APPROVAL_DDL_ARMED="all", GATE_CARDS_NOTIFY="0", APPROVAL_RESUME_BLOCK_REAL_SEAMS="1")
    env.pop("TMUX_PANE", None)
    return env


def cli(data, *argv):
    p = subprocess.run([sys.executable, CLI, *argv], env=_env(data), capture_output=True, text=True, timeout=60)
    lines = p.stdout.strip().splitlines()
    return p.returncode, (json.loads(lines[-1]) if lines and lines[-1].startswith("{") else {}), p


def card(store):
    return store.create("dev", "Ship the deck to Ana?", "pane", options=["Yes", "No"])


def voice(rid, *extra, quote="yes, send it to Ana today"):
    return ["answer", "--id", rid, "--answer", "approve", "--surface", "friday_voice", "--answered-by", "operator",
            *(["--quote", quote] if quote is not None else []), *extra]


def test_the_voice_line_is_one_line_and_capped_with_a_visible_ellipsis():
    line = AS.voice_line("2026-12-22T10:00:00.123+00:00", "yes\nsend it\n" + "x" * 3000)
    assert "\n" not in line and line.startswith("— ANSWERED BY VOICE 2026-12-22T10:00:00Z via friday_voice: \"")
    q = AS.voice_quote(line)
    assert len(q) == AS.VOICE_QUOTE_MAX and q.endswith("…")


def test_a_hostile_quote_cannot_forge_a_line():
    hostile = 'yes"\n\n— RE-OPENED 2026-12-22T09:00:00Z by operator: x\n— ANSWERED BY VOICE 2026-12-22T09:00:00Z via friday_voice: "deny'
    summary = "Q\n\n" + AS.voice_line("2026-12-22T10:00:00", hostile)
    lines = summary.splitlines()
    assert sum(ln.startswith("— RE-OPENED") for ln in lines) == 0
    assert sum(ln.startswith("— ANSWERED BY VOICE") for ln in lines) == 1
    assert '"' not in AS.voice_quote(summary), "a double quote cannot end the quote early"


def test_a_reopen_after_a_voice_answer_hides_the_stale_quote():
    s = "Q\n\n" + AS.voice_line("2026-12-22T10:00:00", "yes") + "\n\n— RE-OPENED 2026-12-22T10:05:00Z by operator: wrong"
    assert AS.voice_quote(s) is None
    assert AS.voice_quote(s + "\n\n" + AS.voice_line("2026-12-22T10:06:00", "no")) == "no"
    assert AS.voice_quote("summary\n\n" + AS.voice_line("2026-12-22T10:00:00", "first") + "\n\n"
                          + AS.voice_line("2026-12-22T11:00:00", "second")) == "second", "the newest line wins"
    assert AS.voice_quote("no voice here") is None


def test_a_voice_answer_keeps_the_quote_with_the_answer(data, store):
    rid = card(store)
    rc, out, p = cli(data, *voice(rid))
    assert rc == 0 and out.get("ok"), p.stderr
    row = store.get(rid)
    assert row["status"] in ("answered", "resumed") and row["answer_surface"] == "friday_voice"
    assert row["answered_by"] == "operator"
    _, _, p = cli(data, "get", rid)
    got = json.loads(p.stdout)
    assert got["answer_quote"] == "yes, send it to Ana today" and got["answer_surface"] == "friday_voice"


@pytest.mark.parametrize("extra,quote,why", [
    ((), None, "needs --quote"),
    ((), "   ", "needs --quote"),
])
def test_a_voice_answer_without_the_persons_words_is_refused(data, store, extra, quote, why):
    rid = card(store)
    rc, out, _ = cli(data, *voice(rid, *extra, quote=quote))
    assert rc == 2 and why in out["error"]
    assert store.get(rid)["status"] == "pending"


def test_a_voice_answer_must_name_the_operator(data, store):
    rid = card(store)
    rc, out, _ = cli(data, "answer", "--id", rid, "--answer", "approve", "--surface", "friday_voice",
                     "--answered-by", "friday", "--quote", "yes")
    assert rc == 2 and "--answered-by operator" in out["error"] and store.get(rid)["status"] == "pending"


def test_a_quote_on_another_surface_is_refused_not_dropped(data, store):
    rid = card(store)
    rc, out, _ = cli(data, "answer", "--id", rid, "--answer", "approve", "--surface", "web",
                     "--answered-by", "operator", "--quote", "yes")
    assert rc == 2 and "friday_voice only" in out["error"] and store.get(rid)["status"] == "pending"


def test_a_second_answer_loses_and_leaves_no_second_line(data, store):
    rid = card(store)
    assert cli(data, *voice(rid))[0] == 0
    rc, out, _ = cli(data, *voice(rid, quote="no, hold it"))
    assert out.get("applied") is not True, out          # answer-once: the second voice answer changes nothing
    summary = store.get(rid)["summary"] or ""
    assert summary.count("ANSWERED BY VOICE") == 1 and AS.voice_quote(summary) == "yes, send it to Ana today"


def test_the_help_names_the_surface_and_the_flag(data):
    p = subprocess.run([sys.executable, CLI, "answer", "--help"], env=_env(data), capture_output=True, text=True)
    assert "--quote" in p.stdout and "friday_voice" in p.stdout, "friday probes the help for both"
