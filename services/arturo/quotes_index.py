"""Search index for the quotes store (plan step 2): FTS5 bm25 + local MiniLM vectors, rank-fused.

A second sidecar, $ORCHESTRA_DIR/state/brain/quotes_index.db, built from quotes.db the way facts_index.db is built
from facts.db, reusing facts_index's helpers by import (the vector byte format, the embedder, the rare-word FTS
query, the fusion and the CPU self-limit). facts_index itself is not changed, and nothing live reads this file.

  - quotes.db is only ever READ here. Quotes are append-only (its triggers refuse DELETE and text changes), so
    `sync` only has to embed the rows past the last one it holds: incremental, one transaction per batch,
    resumable after a stop or `--max-rows`. If quotes.db was replaced (the quote at the index's top row is not
    the one indexed), the index is dropped and rebuilt.
  - meta `complete` is '1' once the index has caught up; search serves nothing from a partial index.

CPU: run under the heavy-job lock (see quotes_sync); the build caps the embedder at 2 threads, and the `index`
command lowers its own priority and pins to cores 6,7 like facts_index's sync.
"""
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

from services.arturo import facts_index as fi
from services.arturo import quotes_budget as qb
from services.arturo import quotes_store as qs

log = logging.getLogger("arturo-quotes-index")

BUILD_THREADS = fi.BUILD_THREADS            # 2: the shared-CPU rule
QUERY_THREADS = fi.QUERY_THREADS
DEPTH = fi.DEPTH

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS doc (rowid INTEGER PRIMARY KEY, quote_id TEXT NOT NULL UNIQUE, "
    "src_n INTEGER NOT NULL, vec BLOB NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_doc_src ON doc(src_n)",
    "CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(text, tokenize='porter unicode61')",
    "CREATE TABLE IF NOT EXISTS df (term TEXT PRIMARY KEY, n INTEGER NOT NULL) WITHOUT ROWID",
    # near-machine (quotes_near): the machine corpus's vectors, and every k-NN skip with what it matched
    "CREATE TABLE IF NOT EXISTS machine_ref (hash TEXT PRIMARY KEY, vec BLOB NOT NULL, ts TEXT, locator TEXT)",
    "CREATE TABLE IF NOT EXISTS cand_near (hash TEXT PRIMARY KEY, vec BLOB NOT NULL, max_cos REAL NOT NULL, "
    "ref_hash TEXT, ref_upto INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS skipped_near_machine (candidate_hash TEXT NOT NULL, candidate_locator TEXT NOT NULL, "
    "ref_hash TEXT NOT NULL, ref_locator TEXT, cos REAL NOT NULL, decided_at TEXT NOT NULL, "
    "PRIMARY KEY (candidate_hash, candidate_locator))",
)


def default_index_path():
    return str(qs.orchestra_dir() / "state" / "brain" / "quotes_index.db")


def _open_rw(path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    con = sqlite3.connect(path, timeout=30.0)
    con.execute("PRAGMA journal_mode=WAL")
    for s in _SCHEMA:
        con.execute(s)
    return con


def _drop_all(con):
    con.execute("DELETE FROM doc")
    con.execute("DELETE FROM fts")
    con.execute("DELETE FROM df")
    fi._set_meta(con, "generation", int(fi._meta(con, "generation", "0")) + 1)


def sync(quotes_path=None, index_path=None, embed=None, batch=256, max_rows=None, threads=BUILD_THREADS):
    """Embed and FTS-index every quote past the last one indexed. Returns {"added", "indexed", "source_rows",
    "behind", "complete", "rebuilt"}."""
    quotes_path = quotes_path or qs.default_db_path()
    index_path = index_path or default_index_path()
    if embed is None:
        embed = fi.fastembed_embedder(min(int(threads), BUILD_THREADS))
    src = qs.open_ro(quotes_path)
    con = _open_rw(index_path)
    added = 0
    rebuilt = False
    try:
        top_src = src.execute("SELECT COALESCE(MAX(n), 0) FROM quotes").fetchone()[0]
        with con:
            row = con.execute("SELECT src_n, quote_id FROM doc ORDER BY src_n DESC LIMIT 1").fetchone()
            if row is not None:
                live = src.execute("SELECT quote_id FROM quotes WHERE n = ?", (row[0],)).fetchone()
                if live is None or live[0] != row[1]:
                    _drop_all(con)
                    rebuilt = True
            mark = con.execute("SELECT COALESCE(MAX(src_n), 0) FROM doc").fetchone()[0]
            if mark < top_src:
                fi._set_meta(con, "complete", "0")
            fi._set_meta(con, "model", fi.MODEL)
            fi._set_meta(con, "dim", fi.DIM)
        while max_rows is None or added < max_rows:
            n = batch if max_rows is None else min(batch, max_rows - added)
            rows = src.execute("SELECT n, quote_id, text FROM quotes WHERE n > ? ORDER BY n LIMIT ?",
                               (mark, n)).fetchall()
            if not rows:
                break
            vecs = qb.embed_bounded(embed, [t or "" for _, _, t in rows], "index")
            with con:
                for (sn, qid, txt), v in zip(rows, vecs):
                    cur = con.execute("INSERT OR REPLACE INTO doc(quote_id, src_n, vec) VALUES (?, ?, ?)",
                                      (qid, sn, fi.to_blob(v)))
                    con.execute("INSERT INTO fts(rowid, text) VALUES (?, ?)", (cur.lastrowid, txt or ""))
                fi._df_add(con, [t for _, _, t in rows])
                fi._set_meta(con, "synced_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            added += len(rows)
            mark = rows[-1][0]
        behind = src.execute("SELECT COUNT(*) FROM quotes WHERE n > ?", (mark,)).fetchone()[0]
        with con:
            if behind == 0:
                fi._set_meta(con, "complete", "1")
            if added:
                con.execute("INSERT INTO fts(fts) VALUES('optimize')")
        indexed = con.execute("SELECT COUNT(*) FROM doc").fetchone()[0]
        return {"added": added, "indexed": indexed, "source_rows": top_src, "behind": behind,
                "complete": behind == 0, "rebuilt": rebuilt}
    finally:
        con.close()
        src.close()


def status(quotes_path=None, index_path=None):
    quotes_path = quotes_path or qs.default_db_path()
    index_path = index_path or default_index_path()
    out = {"index": index_path, "exists": os.path.exists(index_path)}
    if out["exists"]:
        con = fi._open_ro(index_path)
        try:
            out["indexed"] = con.execute("SELECT COUNT(*) FROM doc").fetchone()[0]
            out["mark"] = con.execute("SELECT COALESCE(MAX(src_n), 0) FROM doc").fetchone()[0]
            out["complete"] = fi._meta(con, "complete") == "1"
            out["synced_at"] = fi._meta(con, "synced_at")
            out["model"] = fi._meta(con, "model")
        finally:
            con.close()
    if os.path.exists(quotes_path) and "mark" in out:
        src = qs.open_ro(quotes_path)
        try:
            out["behind"] = src.execute("SELECT COUNT(*) FROM quotes WHERE n > ?", (out["mark"],)).fetchone()[0]
        finally:
            src.close()
    return out


# --- search (synchronous: nothing live calls it in step 2) --------------------------------------------------

_lock = threading.Lock()
_cache = {"key": None, "ids": None, "mat": None, "df": None, "embed": None}


def _reset_for_tests():
    with _lock:
        _cache.update(key=None, ids=None, mat=None, df=None, embed=None)


def _load(index_path):
    """The vectors, ids and word counts, reloaded only when the sidecar file changed."""
    st = os.stat(index_path)
    wal = Path(index_path + "-wal")
    key = (index_path, st.st_ino, st.st_mtime_ns, st.st_size,
           wal.stat().st_mtime_ns if wal.exists() else 0, wal.stat().st_size if wal.exists() else 0)
    with _lock:
        if _cache["key"] == key:
            return _cache["ids"], _cache["mat"], _cache["df"], True
    con = fi._open_ro(index_path)
    try:
        con.execute("BEGIN")
        complete = fi._meta(con, "complete") == "1"
        rows = con.execute("SELECT quote_id, vec FROM doc ORDER BY rowid").fetchall()
        df = dict(con.execute("SELECT term, n FROM df"))
    finally:
        con.close()
    ids = [r[0] for r in rows]
    mat = fi.from_blobs([r[1] for r in rows])
    with _lock:
        _cache.update(key=key if complete else None, ids=ids, mat=mat, df=df)
    return ids, mat, df, complete


def _embedder(embed):
    if embed is not None:
        return embed
    with _lock:
        if _cache["embed"] is None:
            _cache["embed"] = fi.fastembed_embedder(QUERY_THREADS)
        return _cache["embed"]


def search_ids(text, k=10, index_path=None, embed=None, depth=DEPTH):
    """Quote ids for `text`, best first: the bm25 list and the vector list (cosine >= facts_index.min_cos()),
    each `depth` long, fused by reciprocal rank (facts_index.rrf). [] while the index is missing or partial."""
    index_path = index_path or default_index_path()
    if not text or not os.path.exists(index_path):
        return []
    ids, mat, df, complete = _load(index_path)
    if not complete or not ids:
        return []
    np = fi._np()
    q = fi.fts_match(text, df, len(ids))
    fts_ids = []
    if q:
        con = fi._open_ro(index_path)
        try:
            fts_ids = [r[0] for r in con.execute(
                "SELECT doc.quote_id FROM fts JOIN doc ON doc.rowid = fts.rowid WHERE fts MATCH ? "
                "ORDER BY bm25(fts) LIMIT ?", (q, depth))]
        finally:
            con.close()
    qv = np.frombuffer(fi.to_blob(_embedder(embed)([qb.embed_input(text)])[0]), dtype="<f4")
    sims = mat @ qv
    order = np.argsort(-sims)[:depth]
    floor = fi.min_cos()
    vec_ids = [ids[int(i)] for i in order if sims[int(i)] >= floor]
    scores = fi.rrf([fts_ids, vec_ids])
    return [qid for qid, _ in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))][:k]
