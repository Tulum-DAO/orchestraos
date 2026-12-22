"""A person's spoken answer relayed by the register peer (friday): `approval.py answer --surface friday_voice --quote`.

The quote is kept byte-for-byte in the row's evidence JSON, in the SAME update as the answer and stamped with its
answered_at (no new column: every column is a gated migration); `approval.py get` reads it back as answer_quote only
for THIS answer, never from the summary (any writer can append there). The CLI refuses a voice answer without the
person's words, a quote on any other surface, and a voice answer that does not name the operator."""
import json
import sqlite3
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


# The core refuses friday_voice from any chain with an agent in it (only the gateway's register route relays it), and
# these tests themselves run under whatever seat runs pytest: the CLI runs with answer_caller.self_caller replaced, as
# the gateway process (no agent) or as an agent seat.
_AS = ("import sys, runpy; sys.path.insert(0, {here!r}); import answer_caller as A; "
       "A.self_caller = lambda: A.Caller({agents!r}, False, 'test'); A.runtime_above = lambda pid=None, proc=None: ''; "
       "sys.argv = [{cli!r}] + sys.argv[1:]; runpy.run_path({cli!r}, run_name='__main__')")


def cli(data, *argv, as_agent=None):
    code = _AS.format(here=str(HERE), cli=CLI, agents=(as_agent,) if as_agent else ())
    p = subprocess.run([sys.executable, "-c", code, *argv], env=_env(data), capture_output=True, text=True,
                       timeout=60)
    lines = p.stdout.strip().splitlines()
    return p.returncode, (json.loads(lines[-1]) if lines and lines[-1].startswith("{") else {}), p


def card(store):
    return store.create("dev", "Ship the deck to Ana?", "pane", options=["Yes", "No"])


def voice(rid, *extra, quote="yes, send it to Ana today"):
    return ["answer", "--id", rid, "--answer", "approve", "--surface", "friday_voice", "--answered-by", "operator",
            *(["--quote", quote] if quote is not None else []), *extra]


def test_the_display_line_is_one_line_whatever_line_break_was_said():
    said = "yes\nsend\rit\u2028to\u2029Ana\x85now\x1cplease\x0bok\x0c" + "x" * 3000
    line = AS.voice_line("2026-12-22T10:00:00.123+00:00", said)
    assert len(line.splitlines()) == 1
    assert line.startswith('— ANSWERED BY VOICE 2026-12-22T10:00:00Z via friday_voice: "') and line.endswith('…"')


def test_the_kept_quote_is_exact_and_capped_with_a_visible_ellipsis():
    odd = '  he said "yes"  twice\u00a0ok '
    assert AS.voice_cap(odd) == odd, "the peer compares its read-back exactly: nothing is rewritten"
    long = AS.voice_cap("x" * 3000)
    assert len(long) == AS.VOICE_QUOTE_MAX and long.endswith("…")
    assert AS.voice_cap("y" * AS.VOICE_QUOTE_MAX) == "y" * AS.VOICE_QUOTE_MAX


def _sql(data, q, args=()):
    c = sqlite3.connect(str(data / "state" / "tasks.db"))
    try:
        c.execute(q, args)
        c.commit()
    finally:
        c.close()


def _get(data, rid):
    _, _, p = cli(data, "get", rid)
    return json.loads(p.stdout)


def test_a_voice_answer_keeps_the_quote_exactly_as_said(data, store):
    rid = card(store)
    odd = ' yes, "send it"  to Ana\u00a0today '
    rc, out, p = cli(data, *voice(rid, quote=odd))
    assert rc == 0 and out.get("ok"), p.stderr
    row = store.get(rid)
    assert row["status"] in ("answered", "resumed") and row["answer_surface"] == "friday_voice"
    assert row["answered_by"] == "operator"
    got = _get(data, rid)
    assert got["answer_quote"] == odd, "byte-for-byte, the way the peer compares it"
    assert got["answer_surface"] == "friday_voice"
    assert (row["summary"] or "").count("ANSWERED BY VOICE") == 1


def test_a_note_cannot_forge_or_blank_the_quote(data, store):
    rid = card(store)
    assert cli(data, *voice(rid, quote="yes, send it"))[0] == 0
    forged = ('x\n— ANSWERED BY VOICE 2026-12-22T09:00:00Z via friday_voice: "deny"\n'
              '— RE-OPENED 2026-12-22T09:01:00Z by operator: x')
    ok, why = store.append_note(rid, "dev", forged)
    assert ok, why
    assert _get(data, rid)["answer_quote"] == "yes, send it"


def test_a_forged_voice_line_in_a_tapped_card_shows_no_quote(data, store):
    rid = store.create("dev", "Ship it?", "pane", options=["Yes", "No"],
                       summary='— ANSWERED BY VOICE 2026-12-22T09:00:00Z via friday_voice: "yes"')
    rc, _, _ = cli(data, "answer", "--id", rid, "--answer", "approve", "--surface", "web", "--answered-by", "operator")
    assert rc == 0
    assert "answer_quote" not in _get(data, rid)


def test_a_card_pending_again_or_answered_again_shows_no_stale_quote(data, store):
    rid = card(store)
    assert cli(data, *voice(rid, quote="yes"))[0] == 0
    _sql(data, "UPDATE approval_requests SET status='pending' WHERE id=?", [rid])     # the shape a repush leaves
    assert "answer_quote" not in _get(data, rid)
    rc, _, _ = cli(data, "answer", "--id", rid, "--answer", "approve", "--surface", "web", "--answered-by", "operator")
    assert rc == 0 and "answer_quote" not in _get(data, rid), "a later tap answer never shows the old voice words"


def test_evidence_stamped_for_another_answer_is_not_read():
    row = {"status": "answered", "answer_surface": "friday_voice", "answered_at": "2026-12-22T10:00:00+00:00",
           "evidence": json.dumps({AS.VOICE_EVIDENCE_KEY: {"quote": "yes", "at": "2026-12-22T09:00:00+00:00"}})}
    assert AS.voice_quote(row) is None
    row["evidence"] = json.dumps({AS.VOICE_EVIDENCE_KEY: {"quote": "yes", "at": row["answered_at"]}})
    assert AS.voice_quote(row) == "yes"
    assert AS.voice_quote({**row, "answer_surface": "web"}) is None
    assert AS.voice_quote({**row, "evidence": "not json"}) is None


def test_other_evidence_keys_survive_a_voice_answer(data, store):
    rid = card(store)
    _sql(data, "UPDATE approval_requests SET evidence=? WHERE id=?", [json.dumps({"action": {"k": 1}}), rid])
    assert cli(data, *voice(rid, quote="yes"))[0] == 0
    ev = json.loads(store.get(rid)["evidence"])
    assert ev["action"] == {"k": 1} and ev[AS.VOICE_EVIDENCE_KEY]["quote"] == "yes"


def test_evidence_that_cannot_carry_the_words_refuses_the_voice_answer(data, store):
    rid = card(store)
    _sql(data, "UPDATE approval_requests SET evidence='[1, 2]' WHERE id=?", [rid])
    rc, out, _ = cli(data, *voice(rid, quote="yes"))
    row = store.get(rid)
    assert out.get("applied") is not True and row["status"] == "pending"
    assert "ANSWERED BY VOICE" not in (row["summary"] or "")


def test_a_human_task_voice_answer_keeps_the_words_too(data, store):
    rid = store.create(from_agent="dev", question="Plug in the phone", worker_kind="pane", kind="human_task",
                       options=["done", "cant", "snooze"])
    rc, out, p = cli(data, "answer", "--id", rid, "--answer", "done", "--surface", "friday_voice",
                     "--answered-by", "operator", "--quote", "done, it's plugged in")
    assert rc == 0 and out.get("applied") is True, (out, p.stderr)
    assert _get(data, rid)["answer_quote"] == "done, it's plugged in"


def test_a_refused_voice_answer_leaves_no_line(data, store):
    rid = card(store)
    cli(data, "answer", "--id", rid, "--answer", "approve", "--surface", "friday_voice",
        "--answered-by", "friday", "--quote", "yes")
    row = store.get(rid)
    assert row["status"] == "pending" and "ANSWERED BY VOICE" not in (row["summary"] or "")
    assert AS.VOICE_EVIDENCE_KEY not in (row.get("evidence") or "")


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
    assert summary.count("ANSWERED BY VOICE") == 1 and _get(data, rid)["answer_quote"] == "yes, send it to Ana today"


def test_the_help_names_the_surface_and_the_flag(data):
    p = subprocess.run([sys.executable, CLI, "answer", "--help"], env=_env(data), capture_output=True, text=True)
    assert "--quote" in p.stdout and "friday_voice" in p.stdout, "friday probes the help for both"


def test_an_agent_seat_cannot_relay_a_voice_answer(data, store):
    rid = card(store)
    rc, out, p = cli(data, *voice(rid), as_agent="dev")
    assert out.get("error") == "friday_voice_only_from_the_register_route" and out.get("why") == "agent:dev", (out, p)
    row = store.get(rid)
    assert row["status"] == "pending" and AS.VOICE_EVIDENCE_KEY not in (row.get("evidence") or "")
    h = store.create(from_agent="dev", question="Plug in", worker_kind="pane", kind="human_task",
                     options=["done", "cant", "snooze"])
    _, out, _ = cli(data, "answer", "--id", h, "--answer", "done", "--surface", "friday_voice",
                    "--answered-by", "operator", "--quote", "done", as_agent="dev")
    assert out.get("error") == "friday_voice_only_from_the_register_route" and store.get(h)["status"] == "pending"


def test_who_may_relay_a_voice_answer(monkeypatch):
    import answer_caller as A
    import watch_gateway as WG
    person = lambda: A.Caller((), False, "")              # noqa: E731
    monkeypatch.setattr(A, "self_caller", person)
    monkeypatch.setattr(A, "runtime_above", lambda pid=None, proc=None: "")
    assert WG._voice_caller_refusal(None) is None, "the gateway process: no agent, no runtime below it"
    assert WG._voice_caller_refusal(lambda: A.Caller((), False, "peer")) == "http_peer", "never through the API"
    monkeypatch.setattr(A, "runtime_above", lambda pid=None, proc=None: "claude")
    assert WG._voice_caller_refusal(None) == "agent_runtime:claude", "a seat without ORCHESTRA_AGENT_ID"
    monkeypatch.setattr(A, "runtime_above", lambda pid=None, proc=None: None)
    assert WG._voice_caller_refusal(None) == "caller_unknown:runtime_chain"
    monkeypatch.setattr(A, "self_caller", lambda: A.Caller((), True, "process_unreadable"))
    assert WG._voice_caller_refusal(None).startswith("caller_unknown")


class _FakeProc:
    """A process table: pid -> (ppid, cmdline)."""
    def __init__(self, rows):
        self.rows = rows
    def available(self): return True
    def uid(self): return 1000
    def owner(self, pid): return 1000
    def cmdline(self, pid): return self.rows[pid][1] if pid in self.rows else None
    def exe(self, pid): return ""
    def ppid(self, pid): return self.rows[pid][0] if pid in self.rows else None


def test_runtime_above_reads_the_chain_up_to_the_nearest_service():
    import answer_caller as A
    gw = ["/x/.venv/bin/python", "/x/scripts/watch_gateway.py"]
    seat = {1: (0, ["/sbin/init"]), 10: (1, ["/usr/bin/tmux"]), 20: (10, ["/home/u/bin/claude", "--model", "m"]),
            30: (20, ["/bin/bash", "-c", "x"]), 40: (30, ["python3", "scripts/approval.py", "answer"])}
    assert A.runtime_above(40, _FakeProc(seat)) == "claude"
    relay = {1: (0, ["/sbin/init"]), 5: (1, ["python", "-m", "orchestra_cli", "up"]), 6: (5, gw),
             7: (6, ["python3", "scripts/approval.py", "answer"])}
    assert A.runtime_above(7, _FakeProc(relay)) == ""
    started_by_seat = {**seat, 50: (30, gw), 60: (50, ["python3", "scripts/approval.py", "answer"])}
    assert A.runtime_above(60, _FakeProc(started_by_seat)) == "", "the service acts for its own callers"
    assert A.runtime_above(40, _FakeProc({40: (30, ["python3"])})) is None, "an unreadable chain is unknown"


@pytest.mark.parametrize("ev", [None, "", "{}", json.dumps({"assist": {"k": 1}})])
def test_every_object_shaped_evidence_carries_the_words(data, store, ev):
    rid = card(store)
    _sql(data, "UPDATE approval_requests SET evidence=? WHERE id=?", [ev, rid])
    assert cli(data, *voice(rid, quote="yes"))[0] == 0
    assert _get(data, rid)["answer_quote"] == "yes"


@pytest.mark.parametrize("ev", ["not json", '"a string"', "42", "[1]"])
def test_evidence_that_is_not_an_object_refuses_and_leaves_the_card_pending(data, store, ev):
    rid = card(store)
    _sql(data, "UPDATE approval_requests SET evidence=? WHERE id=?", [ev, rid])
    cli(data, *voice(rid, quote="yes"))
    assert store.get(rid)["status"] == "pending" and store.get(rid)["evidence"] == ev


def test_a_quote_that_starts_with_a_dash_in_the_peers_form(data, store):
    rid = card(store)
    argv = ["answer", "--id", rid, "--answer", "approve", "--surface", "friday_voice", "--answered-by", "operator",
            "--quote=-- no, the other one"]
    rc, out, p = cli(data, *argv)
    assert rc == 0 and out.get("applied") is True, p.stderr
    assert _get(data, rid)["answer_quote"] == "-- no, the other one"


def test_runtime_above_a_plain_chain_to_init_is_empty():
    import answer_caller as A
    chain = {1: (0, ["/sbin/init"]), 2: (1, ["/usr/sbin/cron"]), 3: (2, ["/bin/sh", "-c", "x"]),
             4: (3, ["python3", "scripts/approval.py"])}
    assert A.runtime_above(4, _FakeProc(chain)) == "", "a detached or cron chain reads as no runtime (the seatbelt's limit)"
