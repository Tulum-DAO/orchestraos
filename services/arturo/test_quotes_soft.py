"""Plan step 2, round 6 (the ruling after the full gate): cross-conversation templates and the k-NN only SCORE a
turn, never skip it; machine refs come only from explicit-marker machine turns; a dev seat's turns score
`seat-tier`; and audit-skips samples the text-rule skips for a hand check. Synthetic data, fake embedder."""
import json
import sqlite3

from services.arturo import quotes_near as qn
from services.arturo import quotes_score as sc
from services.arturo import quotes_sync as sync
from services.arturo.quotes_testdata import cli_file, cli_row, day_row, make_registry, uid, world, write_jsonl
from services.arturo.test_quotes_sync import NEAR_SESSION, TEMPLATE, _near_world, build


def q(paths, sql, *args):
    con = sqlite3.connect(paths["db"])
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _rules(paths, text_like):
    return [json.loads(r[0]) for r in q(paths, "SELECT s.rules FROM quote_scores s JOIN quotes x USING (quote_id) "
                                               "WHERE x.text LIKE ?", text_like)]


def test_a_template_across_conversations_is_scored_never_skipped(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    build(w)
    rep = sync.sync()
    assert "template" not in rep["cli"]["skipped"] and "template" not in rep["cli-day"]["skipped"]
    assert q(w, "SELECT COUNT(*) FROM quotes WHERE text = ?", TEMPLATE) == [(3,)]
    assert all("template" in r for r in _rules(w, TEMPLATE))
    assert sc.WEIGHTS["template"] == 0.5 == sc.WEIGHTS["near-template"]


def test_a_repeat_inside_one_conversation_is_still_skipped(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    build(w)
    cron = "nightly: sweep the queue, close stale cards and post the digest to the channel"
    write_jsonl(w["day"] / "2026-08-02.jsonl",
                [day_row(cron, ts=f"2026-08-02T0{h}:00:00Z", agent="seat-cron") for h in range(4)])
    assert sync.sync()["cli-day"]["skipped"]["template-repeat"] == 4


def test_the_knn_scores_and_never_skips(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    build(w)
    _near_world(w)
    rep = sync.sync()
    assert "near-machine" not in rep["cli"]["skipped"]
    texts = {r[0] for r in q(w, "SELECT text FROM quotes WHERE conv_id = ?", f"cli:{NEAR_SESSION}")}
    assert "kindly regenerate the daily index and summary back to the fleet" in texts
    assert "near-machine" in _rules(w, "kindly regenerate%")[0]
    assert "near-machine-soft" in _rules(w, "%thanks everyone")[0]
    assert sc.WEIGHTS["near-machine"] == 0.6 and sc.WEIGHTS["near-machine-soft"] == 0.5
    (cos, ref_loc), = q(w, "SELECT n.max_cos, n.ref_locator FROM quote_near n JOIN quotes x USING (quote_id) "
                           "WHERE x.text LIKE 'kindly regenerate%'")
    assert cos >= qn.NEAR_SKIP_COS and uid(30) in ref_loc                # the audit trail: matched ref + cosine
    con = sqlite3.connect(w["index"])
    assert not con.execute("SELECT name FROM sqlite_master WHERE name = 'skipped_near_machine'").fetchall()
    con.close()                                                           # no k-NN skip record: there are no skips
    rec = sync.reconcile()
    assert rec["ok"] is True and "near-machine" not in rec["cli"]["skipped"]
    assert rec["near_machine"]["kept_cos"][">=0.92"] == 1


def test_refs_are_only_explicit_marker_machine_turns(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    build(w)
    cli_file(w["cli"], "-work-seats-bluebird-dev", uid(9008), [
        cli_row("[Mobile video attached: /tmp/clip-from-the-site-visit-on-friday-morning.mp4]", 50, session=uid(9008), ts="2026-10-05T08:00:00Z"),
        cli_row("[MSG from seat-a] ok", 51, session=uid(9008), ts="2026-10-05T08:01:00Z"),
        cli_row("[MSG from seat-a] please rebuild the nightly index and report back to the fleet", 52,
                session=uid(9008), ts="2026-10-05T08:02:00Z")])
    sync.sync()
    con = sqlite3.connect(w["index"])
    locs = [r[0] for r in con.execute("SELECT locator FROM machine_ref")]
    con.close()
    assert any(uid(52) in loc for loc in locs)                           # an explicit marker, long enough
    assert not any(uid(50) in loc or uid(51) in loc for loc in locs)     # attachment-only, and too short
    assert not any(uid(8) in loc or uid(9) in loc for loc in locs)       # template-derived turns never refs
    assert "template" not in qn.MACHINE_REASONS and "template-repeat" not in qn.MACHINE_REASONS


# --- seat-tier ----------------------------------------------------------------------------------------------

AGENTS = {"gm": {"tier": "T0", "cwd": "/work/seats/gm"},
          "pm-bb": {"tier": "T1", "role": "pm", "parent": "gm", "cwd": "/work/seats/pm-bb"},
          "bb-dev": {"tier": "T2", "parent": "pm-bb", "cwd": "/work/seats/pm-bb/bb-dev"},
          "bb-sub": {"parent": "bb-dev", "tier": "T3", "cwd": "/work/seats/pm-bb/bb-sub"},
          "helper": {"parent": "pm-north", "cwd": "/work/helper"}}
PROJECTS = {"northwind": {"name": "Northwind", "aliases": [], "agents": [], "pm": "pm-north", "team": []}}


def test_dev_seat_turns_score_seat_tier(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    make_registry(w["orch"], PROJECTS, [], {}, AGENTS)
    cli_file(w["cli"], "-work-seats", uid(9100), [
        cli_row("ship the dashboard change today please", 1, session=uid(9100), cwd="/work/seats/pm-bb/bb-dev/src"),
        cli_row("ship the pricing change today please", 2, session=uid(9100), cwd="/work/seats/pm-bb/bb-dev")])
    cli_file(w["cli"], "-work-seats-pm", uid(9101), [
        cli_row("what is the status of the board", 3, session=uid(9101), cwd="/work/seats/pm-bb")])
    cli_file(w["cli"], "-work-gm", uid(9102), [cli_row("plan the week with me", 4, session=uid(9102),
                                                        cwd="/work/seats/gm")])
    cli_file(w["cli"], "-work-helper", uid(9103), [cli_row("check the north invoices", 5, session=uid(9103),
                                                            cwd="/work/helper")])
    cli_file(w["cli"], "-work-sub", uid(9104), [cli_row("fix the flaky test now", 6, session=uid(9104),
                                                         cwd="/work/seats/pm-bb/bb-sub")])
    cli_file(w["cli"], "-work-x", uid(9105), [cli_row("an unknown place entirely", 7, session=uid(9105),
                                                       cwd="/somewhere/else")])
    sync.sync()
    tier = {r[0]: "seat-tier" in json.loads(r[1]) for r in q(
        w, "SELECT x.text, s.rules FROM quotes x JOIN quote_scores s USING (quote_id)")}
    assert tier["ship the dashboard change today please"] and tier["ship the pricing change today please"]
    assert tier["check the north invoices"]                               # parent is a project's pm
    assert not tier["fix the flaky test now"]                             # T3, but its parent is no PM: unknown
    assert not tier["what is the status of the board"] and not tier["plan the week with me"]
    assert not tier["an unknown place entirely"]
    assert sc.WEIGHTS["seat-tier"] == 0.3


def test_seat_tier_for_a_session_lost_day_uses_its_agent(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    make_registry(w["orch"], PROJECTS, [], {}, AGENTS)
    build_cli = cli_file(w["cli"], "-work-x", uid(9110), [cli_row("a later transcript turn here", 1,
                                                                  session=uid(9110), ts="2026-10-01T00:00:00Z")])
    assert build_cli.exists()
    write_jsonl(w["day"] / "2026-08-01.jsonl", [day_row("old typed words from the dev seat", agent="bb-dev"),
                                                day_row("old typed words to the pm seat", agent="pm-bb")])
    sync.sync()
    tier = {r[0]: "seat-tier" in json.loads(r[1]) for r in q(
        w, "SELECT x.text, s.rules FROM quotes x JOIN quote_scores s USING (quote_id)")}
    assert tier["old typed words from the dev seat"] and not tier["old typed words to the pm seat"]


# --- audit-skips --------------------------------------------------------------------------------------------

def test_audit_skips_samples_text_rule_skips_with_locators_only(tmp_path, monkeypatch, capsys):
    w = world(tmp_path, monkeypatch)
    build(w)
    sync.sync()
    assert sync.main(["audit-skips", "--n", "50", "--seed", "4"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got and all(set(g) == {"reason", "locator"} for g in got)
    reasons = {g["reason"] for g in got}
    assert {"msg-from", "compaction-summary"} <= reasons
    assert not reasons & {"tool-result", "meta", "sidechain", "sdk-entrypoint", "tmp-project", "no-uuid"}
    assert all("ship the" not in g["locator"] for g in got)               # locators, never text
    assert sync.main(["audit-skips", "--n", "2", "--seed", "4"]) == 0
    two = json.loads(capsys.readouterr().out)
    assert len(two) == 2 and sync.main(["audit-skips", "--n", "2", "--seed", "4"]) == 0
    assert json.loads(capsys.readouterr().out) == two                     # the same seed, the same sample
