"""Plan step 2: the quotes index sidecar (quotes_index.db) and quotes_store.search. Synthetic data only.

The real model is never loaded: the embedder is a fake where words that mean the same thing share one vector
direction (as in test_facts_hybrid), so a reworded question still finds its quote by vector."""
import hashlib
import json

import numpy as np
import pytest

from services.arturo import facts_index as fi
from services.arturo import quotes_index as qi
from services.arturo import quotes_store as qs
from services.arturo import quotes_sync

_CONCEPT = {"automobile": "car", "vehicle": "car", "repaired": "fix", "mechanic": "fix", "invoice": "bill",
            "payment": "bill", "paid": "bill"}


def _vec(text):
    v = np.zeros(fi.DIM, dtype=np.float32)
    for w in text.lower().replace(".", " ").replace(",", " ").replace("?", " ").split():
        w = _CONCEPT.get(w, w)
        if len(w) < 3 or w in fi._STOP:
            continue
        v[int(hashlib.sha1(w.encode()).hexdigest(), 16) % fi.DIM] += 1.0
    if not v.any():
        v[0] = 1.0
    return v / np.linalg.norm(v)


def fake_embed(texts):
    return [_vec(t) for t in texts]


TEXTS = ["the car needs a fix before friday", "the invoice is paid in full", "the dog has a vet visit",
         "lunch with the design team", "move the launch to monday"]


def _add(con, texts, start=0):
    qs.add_conversation(con, {"conv_id": "voice:t", "source": "voice", "source_ref": "t", "meta": {}})
    for i, text in enumerate(texts, start):
        src, ref, key = qs.key_voice_thread("t", i)
        qs.add_quote(con, {"quote_id": qs.quote_id(src, ref, key), "source": src, "turn_key": key,
                           "conv_id": "voice:t", "seq": i, "ts": qs.iso_utc(1790000000 + i), "speaker": "op-one",
                           "speaker_raw": "user", "speaker_how": "source-field", "text": text,
                           "locator": f"threads.db:t:{i}", "meta": {}})
    con.commit()


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))

    def no_real_model(threads):
        raise ImportError("tests never load the real model")
    monkeypatch.setattr(fi, "fastembed_embedder", no_real_model)
    qi._reset_for_tests()
    con = qs.open_db()
    _add(con, TEXTS)
    yield con
    con.close()
    qi._reset_for_tests()


def test_paths_are_sidecars_under_state_brain(store, tmp_path):
    assert qi.default_index_path() == str(tmp_path / "state" / "brain" / "quotes_index.db")
    assert qs.default_db_path() == str(tmp_path / "state" / "brain" / "quotes.db")


def test_sync_indexes_everything_then_nothing(store):
    out = qi.sync(embed=fake_embed)
    assert out["added"] == 5 and out["complete"] is True and out["behind"] == 0
    assert qi.sync(embed=fake_embed)["added"] == 0
    st = qi.status()
    assert st["indexed"] == 5 and st["behind"] == 0 and st["complete"] is True


def test_sync_is_incremental_and_resumable(store):
    out = qi.sync(embed=fake_embed, max_rows=2, batch=1)
    assert out["added"] == 2 and out["complete"] is False and out["behind"] == 3
    assert qs.search("dog vet", embed=fake_embed) == []                  # a partial index serves nothing
    assert qi.sync(embed=fake_embed)["added"] == 3
    _add(store, ["a new quote about the vehicle"], start=10)
    out = qi.sync(embed=fake_embed)
    assert out["added"] == 1 and out["indexed"] == 6


def test_search_fuses_words_and_meaning(store):
    qi.sync(embed=fake_embed)
    hits = qs.search("was the automobile repaired", k=3, embed=fake_embed)
    assert hits and hits[0]["text"] == "the car needs a fix before friday"     # no shared word: vectors find it
    hits = qs.search("launch monday", k=2, embed=fake_embed)
    assert hits[0]["text"] == "move the launch to monday"
    assert hits[0]["speaker"] == "op-one" and hits[0]["conv_id"] == "voice:t"


def test_search_without_an_index_is_empty(store):
    assert qs.search("anything", embed=fake_embed) == []


def test_a_replaced_store_rebuilds_the_index(store, tmp_path):
    qi.sync(embed=fake_embed)
    store.close()
    for suffix in ("", "-wal", "-shm"):
        p = tmp_path / "state" / "brain" / f"quotes.db{suffix}"
        if p.exists():
            p.unlink()
    con = qs.open_db()
    _add(con, ["only one quote now about the invoice"], start=50)
    con.close()
    out = qi.sync(embed=fake_embed)
    assert out["rebuilt"] is True and out["indexed"] == 1
    assert [h["text"] for h in qs.search("payment", embed=fake_embed)] == ["only one quote now about the invoice"]


def test_build_threads_are_capped_at_two(store, monkeypatch):
    asked = []

    def spy(threads):
        asked.append(threads)
        return fake_embed
    monkeypatch.setattr(fi, "fastembed_embedder", spy)
    qi.sync(threads=8)
    assert asked == [2]


def test_index_command_self_limits_cpu(store, monkeypatch, capsys):
    yielded = []
    monkeypatch.setattr(fi, "_yield_cpu", lambda: yielded.append(1))
    monkeypatch.setattr(fi, "fastembed_embedder", lambda threads: fake_embed)
    assert quotes_sync.main(["index"]) == 0
    assert yielded == [1] and json.loads(capsys.readouterr().out)["added"] == 5


def test_search_can_leave_out_machine_suspects(store):
    from services.arturo import quotes_score
    qs.add_conversation(store, {"conv_id": "cli:s", "source": "cli", "source_ref": "s", "meta": {}})
    for i, text in enumerate(["DEPLOY REPORT: the launch moved to monday", "the launch moved to monday, ok"]):
        qs.add_quote(store, {"quote_id": f"cli-{i}", "source": "cli", "turn_key": f"u{i}", "conv_id": "cli:s",
                             "seq": i, "ts": qs.iso_utc(i), "speaker": "op-one", "speaker_raw": "user",
                             "speaker_how": "by-elimination", "text": text, "locator": f"f#{i}", "meta": {}})
    store.commit()
    quotes_score.rescore(store)
    qi.sync(embed=fake_embed)
    every = {h["quote_id"] for h in qs.search("launch moved monday", k=10, embed=fake_embed)}
    assert {"cli-0", "cli-1"} <= every
    calm = [h["quote_id"] for h in qs.search("launch moved monday", k=10, embed=fake_embed, max_suspect=0.3)]
    assert "cli-1" in calm and "cli-0" not in calm
    assert any(q.startswith("cli-") is False for q in calm)             # unscored (not by-elimination) stay in
