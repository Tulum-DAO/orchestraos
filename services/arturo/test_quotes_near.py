"""Plan step 2, round 4: near-machine, a k-NN check of a by-elimination turn against the turns already known to
be machine-made. Fake embedder only (quotes_testdata.fake_embed): the real model is never loaded here."""
import sqlite3

import numpy as np
import pytest

from services.arturo import quotes_near as qn
from services.arturo import quotes_sources as src
from services.arturo import quotes_store as qs
from services.arturo.quotes_testdata import fake_embed

MACHINE = "please rebuild the nightly index and report back"


class Counting:
    def __init__(self):
        self.texts = []

    def __call__(self, texts):
        self.texts.extend(texts)
        return fake_embed(texts)


@pytest.mark.parametrize("cos,want", [(1.0, "strong"), (0.92, "strong"), (0.9199, "soft"), (0.80, "soft"),
                                      (0.7999, None), (0.0, None)])
def test_thresholds(cos, want):
    assert qn.verdict(cos) == want


def test_the_machine_corpus_reasons():
    for r in ("msg-from", "task-notification", "seat-init", "compaction-summary", "hydrate-digest",
              "sdk-entrypoint", "msg-id", "bracket-tag", "embedded-inject", "you-were"):
        assert r in qn.MACHINE_REASONS, r
    for r in ("tool-result", "meta", "pasted-only", "empty", "attachment-only", "near-machine", "relayed",
              "operator-third-person", "template", "template-repeat"):
        assert r not in qn.MACHINE_REASONS, r


def test_corpus_dedups_by_hash_and_caps_newest_first(monkeypatch):
    monkeypatch.setattr(qn, "CORPUS_CAP", 2)
    rows = [(qs.key_hash("a one"), "2026-10-01T00:00:00.000Z", "a one", "f#1"),
            (qs.key_hash("a one"), "2026-10-03T00:00:00.000Z", "a one", "f#2"),
            (qs.key_hash("b two"), "2026-10-02T00:00:00.000Z", "b two", "f#3"),
            (qs.key_hash("c three"), "2026-09-01T00:00:00.000Z", "c three", "f#4")]
    got = qn.corpus(rows)
    assert [r[2] for r in got] == ["a one", "b two"] and got[0][1:] == ("2026-10-03T00:00:00.000Z", "a one", "f#2")


def test_refs_are_incremental_and_a_dry_run_writes_nothing(tmp_path):
    idx = str(tmp_path / "quotes_index.db")
    rows = [(qs.key_hash(t), "2026-10-01T00:00:00.000Z", t, f"f#{i}")
            for i, t in enumerate((MACHINE, "status digest for the fleet", "rotate the seat now"))]
    e = Counting()
    refs = qn.load_refs(idx, rows, e, write=True)
    assert len(refs.hashes) == 3 and len(e.texts) == 3
    e2 = Counting()
    more = rows + [(qs.key_hash("a fresh machine line"), "2026-10-02T00:00:00.000Z", "a fresh machine line", "g#1")]
    refs = qn.load_refs(idx, more, e2, write=True)
    assert len(refs.hashes) == 4 and e2.texts == ["a fresh machine line"]
    e3 = Counting()
    dry = qn.load_refs(idx, more + [(qs.key_hash("dry only"), "2026-10-03T00:00:00.000Z", "dry only", "h#1")], e3,
                       write=False)
    assert len(dry.hashes) == 5 and e3.texts == ["dry only"]
    con = sqlite3.connect(idx)
    assert con.execute("SELECT COUNT(*) FROM machine_ref").fetchone()[0] == 4
    con.close()


def test_a_paraphrase_of_a_machine_line_is_near_and_an_unrelated_line_is_not(tmp_path):
    idx = str(tmp_path / "quotes_index.db")
    refs = qn.load_refs(idx, [(qs.key_hash(MACHINE), "2026-10-01T00:00:00.000Z", MACHINE, "f#7")], fake_embed,
                        write=True)
    (para, other) = qn.nearest(refs, ["kindly regenerate the daily index and summary back",
                                      "lunch with the design team on friday next week, all of us"], fake_embed)
    assert para[0] >= qn.NEAR_SKIP_COS and para[1] == qs.key_hash(MACHINE) and refs.locator(para[1]) == "f#7"
    assert other[0] < qn.NEAR_SOFT_COS


def test_short_turns_go_by_the_rules_only(tmp_path):
    short = "rebuild the nightly index"                       # under 40 chars, identical to a machine ref
    assert len(qs.key_text(short)) < qn.NEAR_MIN_CHARS
    refs = qn.load_refs(str(tmp_path / "i.db"), [(qs.key_hash(short), "t", short, "f#1")], fake_embed, write=False)
    assert qn.nearest(refs, [short], fake_embed) == [(0.0, None)]


def test_no_refs_means_no_embedding_at_all(tmp_path):
    e = Counting()
    refs = qn.load_refs(str(tmp_path / "i.db"), [], e, write=True)
    assert qn.nearest(refs, ["anything"], e) == [(0.0, None)] and e.texts == []


def test_machine_text_is_cut_redacted_and_bounded():
    secret = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # pragma: allowlist secret (fake test fixture)
    t = qn.machine_text("<system-reminder>x</system-reminder>[IMAGE: /tmp/a.png] use " + secret + " " + "y" * 5000)
    assert secret not in t and "system-reminder" not in t and "IMAGE" not in t and len(t) <= qn.REF_CHARS


def test_matrix_rows_are_unit_vectors(tmp_path):
    refs = qn.load_refs(str(tmp_path / "i.db"), [(qs.key_hash(MACHINE), "t", MACHINE, "f#1")], fake_embed,
                        write=False)
    assert np.allclose(np.linalg.norm(refs.mat, axis=1), 1.0)
    assert isinstance(src.CLI_SKIP, tuple)


def test_audit_sample_reads_scored_quotes_locators_only(tmp_path):
    db = str(tmp_path / "quotes.db")
    con = qs.open_db(db)
    qs.add_conversation(con, {"conv_id": "cli:s", "source": "cli", "source_ref": "s", "meta": {}})
    for i, cos in enumerate((0.95, 0.97, 0.85)):
        qs.add_quote(con, {"quote_id": f"q{i}", "source": "cli", "turn_key": f"u{i}", "conv_id": "cli:s", "seq": i,
                           "ts": qs.iso_utc(i), "speaker": "op-one", "speaker_raw": "user",
                           "speaker_how": "by-elimination", "text": f"words {i}", "locator": f"cand#{i}", "meta": {}})
        con.execute("INSERT INTO quote_near VALUES (?, ?, 'r1', 'ref#1')", (f"q{i}", cos))
    con.commit()
    con.close()
    rows = qn.audit_sample(db, n=5, seed=3)
    assert sorted(r["candidate_locator"] for r in rows) == ["cand#0", "cand#1"]          # the strong ones
    assert set(rows[0]) == {"candidate_locator", "cos", "ref_locator"}                  # never text
    assert qn.audit_sample(db, n=1, seed=3) == qn.audit_sample(db, n=1, seed=3)
    assert qn.near_count(db) == 2 and qn.near_count(db, min_cos=0.8) == 3


def test_the_score_and_the_sync_use_the_same_constants():
    from services.arturo import quotes_score, quotes_sync
    assert quotes_score.NEAR_SOFT_COS == qn.NEAR_SOFT_COS and quotes_score.NEAR_SKIP_COS == qn.NEAR_SKIP_COS
    assert quotes_score.REPEAT_MIN_TIMES == quotes_sync.REPEAT_MIN_TIMES
