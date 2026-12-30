"""Plan step 2, round 2: the machine_suspect score (soft signals, none of which skips a turn on its own) and the
template counts it reads. Synthetic data only."""
import json
import sqlite3

import pytest

from services.arturo import quotes_score as sc
from services.arturo import quotes_store as qs

LONG_TPL = "Please run the nightly checklist for the whole fleet and report every failing step back to me"


@pytest.mark.parametrize("rule,text", [
    ("shouty-lead", "STATUS UPDATE: all green"),
    ("shouty-lead", "NIGHTLY RUN(3) finished"),
    ("fleet-path", "open /tmp/agent-msg-123.md and look"),
    ("fleet-path", "read /tmp/agent-notes first"),
    ("fleet-path", "use msg_store.py to send it"),
    ("seat-name", "ask bluebird-gen12 about it"),
    ("seat-name", "ask seat-g4 about it"),
    ("seat-name", "ask bluebird-dev about it"),
    ("long", "word " * 400),
    ("report-lead", "Merged the quotes branch and deployed it"),
    ("report-lead", "Done: README updated for the new flag"),
])
def test_each_text_signal_fires_alone_with_its_weight(rule, text):
    score, rules = sc.score_text(text)
    assert rules == [rule] and score == pytest.approx(sc.WEIGHTS[rule])


def test_report_lead_needs_the_verb_close_to_the_opening():
    assert sc.score_text("Done with lunch, let us talk later about what got merged")[1] == []
    assert sc.score_text("PRs need review before anything is merged")[1] == []


def test_plain_words_score_zero():
    assert sc.score_text("move the launch to friday please") == (0.0, [])
    assert sc.score_text("Status: fine, nothing new")[1] == []           # not shouty: lower case follows


def test_count_signals_and_the_combination():
    s, rules = sc.score_text(LONG_TPL, text_convs=2, prefix_convs=3)
    assert rules == ["near-template"] and s == pytest.approx(sc.WEIGHTS["near-template"])
    s, rules = sc.score_text(LONG_TPL, text_convs=3, prefix_convs=3)
    assert rules == ["template"] and s == pytest.approx(0.5)            # the full match subsumes the prefix one
    s, rules = sc.score_text("STATUS UPDATE: ask bluebird-dev", text_convs=0)
    w = sc.WEIGHTS
    assert rules == ["shouty-lead", "seat-name"]
    assert s == pytest.approx(1 - (1 - w["shouty-lead"]) * (1 - w["seat-name"]))
    assert 0.0 <= sc.score_text("STATUS: x /tmp/agent-msg-9.md bluebird-dev " + "y" * 1600,
                                text_convs=5, prefix_convs=5)[0] <= 1.0


def test_template_keys_only_for_long_texts():
    assert sc.template_keys("short text") is None
    th, ph = sc.template_keys(LONG_TPL)
    assert th == qs.norm_hash(LONG_TPL)
    assert ph == sc.template_keys(LONG_TPL + " and more words at the end")[1]       # same 60-char prefix


def _store(tmp_path):
    con = qs.open_db(str(tmp_path / "quotes.db"))
    for i, (how, text) in enumerate([("by-elimination", "STATUS UPDATE: done"), ("by-elimination", "plain words"),
                                     ("source-field", "STATUS UPDATE: voice side"),
                                     ("by-elimination", LONG_TPL)]):
        conv = f"cli:s{i}"
        qs.add_conversation(con, {"conv_id": conv, "source": "cli", "source_ref": f"s{i}", "meta": {}})
        qs.add_quote(con, {"quote_id": f"q{i}", "source": "cli", "turn_key": f"u{i}", "conv_id": conv, "seq": i,
                           "ts": qs.iso_utc(i), "speaker": "op-one", "speaker_raw": "user", "speaker_how": how,
                           "text": text, "locator": f"f#{i}", "meta": {}})
    con.commit()
    return con


def test_rescore_covers_by_elimination_quotes_and_is_idempotent(tmp_path):
    con = _store(tmp_path)
    assert sc.rescore(con) == 3
    rows = {r[0]: (r[1], json.loads(r[2])) for r in con.execute("SELECT quote_id, machine_suspect, rules FROM quote_scores")}
    assert set(rows) == {"q0", "q1", "q3"}                               # the voice quote is not by elimination
    assert rows["q0"] == (pytest.approx(sc.WEIGHTS["shouty-lead"]), ["shouty-lead"])
    assert rows["q1"] == (0.0, [])
    before = con.total_changes
    assert sc.rescore(con) == 0 and con.total_changes == before


def test_a_turn_that_becomes_a_template_later_is_flagged_on_rescore(tmp_path):
    con = _store(tmp_path)
    sc.rescore(con)
    th, ph = sc.template_keys(LONG_TPL)
    sc.note_candidates(con, [(th, ph, "cli:s3"), (th, ph, "cli-day:a:2026-08-01"), (th, ph, "cli-day:b:2026-08-01")])
    assert sc.rescore(con) == 1
    s, rules = con.execute("SELECT machine_suspect, rules FROM quote_scores WHERE quote_id = 'q3'").fetchone()
    assert json.loads(rules) == ["template"] and s == pytest.approx(sc.WEIGHTS["template"])
    assert con.execute("SELECT text FROM quotes WHERE quote_id = 'q3'").fetchone()[0] == LONG_TPL   # never deleted


def test_scores_table_is_mutable_quotes_are_not(tmp_path):
    con = _store(tmp_path)
    sc.rescore(con)
    con.execute("UPDATE quote_scores SET machine_suspect = 0.5 WHERE quote_id = 'q1'")
    with pytest.raises(sqlite3.DatabaseError):
        con.execute("UPDATE quotes SET text = 'x' WHERE quote_id = 'q1'")


def test_near_machine_soft_signal():
    s, rules = sc.score_text("plain words here", near_cos=0.85)
    assert rules == ["near-machine-soft"] and s == pytest.approx(sc.WEIGHTS["near-machine-soft"]) == pytest.approx(0.5)
    assert sc.score_text("plain words here", near_cos=0.79)[1] == []


def test_rescore_reads_near_cos_and_repeats(tmp_path):
    con = _store(tmp_path)
    con.execute("INSERT INTO quote_near(quote_id, max_cos, ref_hash) VALUES ('q1', 0.85, 'r')")
    for i in range(4):
        con.execute("INSERT INTO conv_text_turns VALUES ('cli:s3', ?, ?)", (qs.key_hash(LONG_TPL), f"x{i}"))
    sc.rescore(con)
    rules = {q: json.loads(r) for q, r in con.execute("SELECT quote_id, rules FROM quote_scores")}
    assert rules["q1"] == ["near-machine-soft"] and rules["q3"] == ["template-repeat"]


# --- round 7: test-harness probes score `harness` --------------------------------------------------------------
# The explicit skip rows (askuser-probe, askuser-invoke, reply-ok) drop their exact shapes before a turn is stored,
# and the skip audit found none of the operator's words among them. `harness` scores the broader shapes that are
# kept. Every text below must be one the reader stores: test_harness_examples_are_stored guards that.

HARNESS_KEPT = [
    "Reply with exactly the word banana and nothing else",
    "please respond with only OK",
    "Call the WebSearch tool and tell me what it returns",
    "use the screenshot tool now",
    "invoke the screenshot tool",
    "This is a UI test, ignore it",
    "this is a gateway test",
    "This is a canary test from the deploy",
    "ping",
    "  Pong! ",
]


@pytest.mark.parametrize("text", HARNESS_KEPT)
def test_harness_examples_are_stored(text):
    from services.arturo import quotes_sources as qsrc
    assert qsrc.text_skip_reason(text) is None


@pytest.mark.parametrize("text", HARNESS_KEPT)
def test_harness_probes_score(text):
    s, rules = sc.score_text(text)
    assert "harness" in rules and sc.WEIGHTS["harness"] == 0.6


@pytest.mark.parametrize("text", [
    "ping me when the deploy is done",
    "reply to the client with the new quote",
    "we should use the new pricing tool later",
    "this is a test of patience",
])
def test_harness_near_misses_do_not_score(text):
    assert "harness" not in sc.score_text(text)[1]


def test_fleet_path_comes_from_the_data_dir_and_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "fleetroot"))
    monkeypatch.setenv("QUOTES_FLEET_PATHS", "ops/relay-box/")
    assert "fleet-path" in sc.score_text("look in fleetroot/state for it")[1]
    assert "fleet-path" in sc.score_text("see ops/relay-box/inbox")[1]
    assert "fleet-path" not in sc.score_text("look in the garden for it")[1]
