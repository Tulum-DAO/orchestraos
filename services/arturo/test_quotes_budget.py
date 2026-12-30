"""Plan step 2, round 5: a bounded, resumable, observable build. Embed inputs are capped and length-sorted, a sync
stops itself on a time budget and resumes, the transcript scan and the candidate vectors are cached, and progress
shows on stderr. Fake embedder and fake clock only; synthetic data only."""
import json
import sqlite3

import pytest

from services.arturo import quotes_budget as qb
from services.arturo import quotes_index as qi
from services.arturo import quotes_near as qn
from services.arturo import quotes_sources as src
from services.arturo import quotes_store as qs
from services.arturo import quotes_sync as sync
from services.arturo.quotes_testdata import cli_file, cli_row, fake_embed, uid, world
from services.arturo.test_quotes_sync import build, dump


class Recorder:
    """A fake embedder that records every input it is handed."""

    def __init__(self):
        self.inputs = []

    def __call__(self, texts):
        texts = list(texts)
        self.inputs.extend(texts)
        return fake_embed(texts)


# --- 2: bounded, length-sorted embed inputs -----------------------------------------------------------------

def test_a_huge_text_reaches_the_embedder_cut_to_the_cap():
    rec = Recorder()
    vecs = qb.embed_bounded(rec, ["word " * 20000, "short text here"])
    assert len(vecs) == 2 and max(len(t) for t in rec.inputs) <= qb.EMBED_CHARS == 1000
    assert rec.inputs == sorted(rec.inputs, key=len)                     # sorted: padding stays small
    assert list(vecs[1]) == list(fake_embed(["short text here"])[0])     # results come back in input order


def test_a_100k_text_costs_what_a_1k_text_costs():
    rec_big, rec_small = Recorder(), Recorder()
    qb.embed_bounded(rec_big, ["alpha beta " * 10000])
    qb.embed_bounded(rec_small, [("alpha beta " * 10000)[:1000]])
    assert len(rec_big.inputs[0]) == len(rec_small.inputs[0]) <= 1000


def test_refs_and_candidates_are_both_bounded_and_the_ref_hash_is_on_the_full_text(tmp_path):
    rec = Recorder()
    head = "please rebuild the nightly index and report back to the fleet " * 20      # > 1000 chars
    a, b = head + "tail one", head + "tail two"
    ha, _ = src.machine_row(a)
    hb, _ = src.machine_row(b)
    assert ha != hb and ha == qs.key_hash(a)                              # same first 1000 chars, two refs
    rows = [(ha, "t1", src.machine_row(a)[1], "f#1"), (hb, "t2", src.machine_row(b)[1], "f#2")]
    refs = qn.load_refs(str(tmp_path / "i.db"), rows, rec, write=True)
    qn.nearest(refs, ["x " * 60000 + " please rebuild the nightly index"], rec)
    assert len(refs.hashes) == 2 and max(len(t) for t in rec.inputs) <= qb.EMBED_CHARS


def test_the_index_build_is_bounded_too(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    con = qs.open_db()
    qs.add_conversation(con, {"conv_id": "voice:t", "source": "voice", "source_ref": "t", "meta": {}})
    qs.add_quote(con, {"quote_id": "q1", "source": "voice", "turn_key": "1", "conv_id": "voice:t", "seq": 1,
                       "ts": qs.iso_utc(1), "speaker": "assistant", "speaker_raw": "assistant",
                       "speaker_how": "source-field", "text": "long answer " * 9000, "locator": "l", "meta": {}})
    con.commit()
    con.close()
    rec = Recorder()
    qi.sync(embed=rec)
    assert rec.inputs and max(len(t) for t in rec.inputs) <= qb.EMBED_CHARS


# --- 3: a time budget stops cleanly at a batch boundary, and the next run resumes ---------------------------

class FakeClock:
    def __init__(self, step_s):
        self.t, self.step = 0.0, step_s

    def __call__(self):
        self.t += self.step
        return self.t


def test_max_minutes_stops_cleanly_and_the_rerun_resumes(tmp_path, monkeypatch, capsys):
    paths = world(tmp_path, monkeypatch)
    build(paths)
    out = sync.sync(max_minutes=1, clock=FakeClock(25.0))               # the budget runs out after a few checks
    assert out["stopped"] == "time-budget" and out["phase"]
    first = dump(paths)
    out2 = sync.sync()
    assert "stopped" not in out2
    resumed = dump(paths)
    full = tmp_path / "full"
    full.mkdir()
    paths2 = world(full, monkeypatch)
    build(paths2)
    sync.sync()
    assert sorted(r[1] for r in dump(paths2)["quotes"]) == sorted(r[1] for r in resumed["quotes"])
    assert len(first["quotes"]) <= len(resumed["quotes"])
    assert sync.reconcile()["ok"] is True


def test_the_cli_prints_the_stop_and_exits_zero(tmp_path, monkeypatch, capsys):
    paths = world(tmp_path, monkeypatch)
    build(paths)
    monkeypatch.setattr(qb, "monotonic", FakeClock(25.0))
    assert sync.main(["sync", "--max-minutes", "1"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["stopped"] == "time-budget"


def test_no_budget_never_stops():
    b = qb.Budget(None, clock=FakeClock(1e9))
    for _ in range(5):
        b.check("x")


# --- 4: the transcript scan is cached per file signature ----------------------------------------------------

def _clear_checkpoints(paths):
    con = sqlite3.connect(paths["db"])
    con.execute("DELETE FROM checkpoints")
    con.commit()
    con.close()


def test_a_resume_does_not_rescan_unchanged_transcripts(tmp_path, monkeypatch):
    paths = world(tmp_path, monkeypatch)
    build(paths)
    sync.sync()
    _clear_checkpoints(paths)                                           # force a full plan: only the cache can help
    reads = []
    real = src.CliReader._read

    def counting(self, path):
        reads.append(path.name)
        return real(self, path)
    monkeypatch.setattr(src.CliReader, "_read", counting)
    rep = sync.sync()
    assert reads == [] and all(rep[s]["added"] == 0 for s in qs.SOURCES)   # every transcript came from the cache
    _clear_checkpoints(paths)
    cli_file(paths["cli"], "-work-seats-bluebird-dev", uid(9007), [cli_row("one more thing to ship", 40,
                                                                            session=uid(9007),
                                                                            ts="2026-10-04T08:00:00Z")])
    sync.sync()
    assert reads == [f"{uid(9007)}.jsonl"]                               # only the new file is parsed


def test_the_scan_cache_is_dropped_when_the_rules_change(tmp_path, monkeypatch):
    paths = world(tmp_path, monkeypatch)
    build(paths)
    sync.sync()
    _clear_checkpoints(paths)
    reads = []
    real = src.CliReader._read

    def counting(self, path):
        reads.append(path.name)
        return real(self, path)
    monkeypatch.setattr(src.CliReader, "_read", counting)
    monkeypatch.setenv("QUOTES_OPERATOR_ALIASES", "Op One,the boss,someone new")   # third-person rule changes
    sync.sync()
    assert reads                                                         # rescanned under the new rules


def test_cached_and_fresh_scans_decide_the_same(tmp_path, monkeypatch):
    paths = world(tmp_path, monkeypatch)
    build(paths)
    sync.sync(max_minutes=1, clock=FakeClock(25.0))
    sync.sync()
    rec = sync.reconcile()                                               # reads through the cache
    fresh = sync.reconcile(use_cache=False)
    assert rec == fresh and rec["ok"] is True


def test_candidate_vectors_are_cached_and_only_new_refs_are_compared(tmp_path):
    idx = str(tmp_path / "i.db")
    m = "please rebuild the nightly index and report back to the fleet"
    refs = qn.load_refs(idx, [(qs.key_hash(m), "t", m, "f#1")], fake_embed, write=True)
    rec = Recorder()
    cand = "kindly regenerate the daily index and summary back to the fleet"
    first = qn.nearest(refs, [cand], rec, index_path=idx, write=True)
    assert rec.inputs == [cand]
    rec2 = Recorder()
    again = qn.nearest(refs, [cand], rec2, index_path=idx, write=True)
    assert again == first and rec2.inputs == []                          # no re-embedding
    other = "lunch with the design team on friday next week, all of us"
    refs = qn.load_refs(idx, [(qs.key_hash(m), "t", m, "f#1"), (qs.key_hash(other), "t2", other, "f#2")],
                        fake_embed, write=True)
    rec3 = Recorder()
    (cos, ref), = qn.nearest(refs, [other + " together"], rec3, index_path=idx, write=True)
    assert ref == qs.key_hash(other) and rec3.inputs == [other + " together"]
    con = sqlite3.connect(idx)
    assert con.execute("SELECT COUNT(*) FROM cand_near").fetchone()[0] == 2
    con.close()


# --- 5: throughput on stderr --------------------------------------------------------------------------------

def test_progress_lines_go_to_stderr(capsys, monkeypatch):
    monkeypatch.setattr(qb, "PROGRESS_EVERY", 1)
    qb.embed_bounded(fake_embed, ["a text"] * 600, phase="refs")
    err = capsys.readouterr().err
    lines = [json.loads(x) for x in err.splitlines() if x.startswith("{")]
    assert lines and lines[0]["phase"] == "refs" and {"rows", "rows_per_s", "mean_chars"} <= set(lines[0])



# --- round 7: the audits reuse the scan cache, or refuse --------------------------------------------------------

def test_audit_skips_refuses_to_rescan_without_a_cache(tmp_path, monkeypatch, capsys):
    paths = world(tmp_path, monkeypatch)
    build(paths)
    assert sync.main(["audit-skips", "--n", "5"]) == 2                  # no store, so no cache: refuse
    err = json.loads(capsys.readouterr().out)
    assert err["error"].startswith("scan cache") and err["files"] > 0 and err["cache_hits"] == 0
    assert sync.main(["audit-skips", "--n", "5", "--allow-scan"]) == 0
    capsys.readouterr()
    assert sync.main(["reconcile"]) == 2                                 # the same for reconcile
    capsys.readouterr()


def test_audits_run_from_the_cache_without_parsing(tmp_path, monkeypatch, capsys):
    paths = world(tmp_path, monkeypatch)
    build(paths)
    sync.sync()
    reads = []
    real = src.CliReader._read

    def counting(self, path):
        reads.append(path.name)
        return real(self, path)
    monkeypatch.setattr(src.CliReader, "_read", counting)
    assert sync.main(["audit-skips", "--n", "5"]) == 0
    assert sync.main(["reconcile"]) == 0
    assert reads == []


def test_a_changed_rules_key_is_a_cache_miss_not_a_silent_rescan(tmp_path, monkeypatch, capsys):
    paths = world(tmp_path, monkeypatch)
    build(paths)
    sync.sync()
    monkeypatch.setenv("QUOTES_OPERATOR_ALIASES", "someone else entirely")
    assert sync.main(["audit-skips"]) == 2
    assert json.loads(capsys.readouterr().out)["cache_hits"] == 0
