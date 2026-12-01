"""near-machine: a by-elimination turn that MEANS the same as a turn already known to be machine-made (plan step 2,
round 4). Plain rules keep missing new phrasings of the same fleet prompts; this generalises them.

The machine corpus is every transcript turn the CLI reader skipped for a machine reason (MACHINE_REASONS), plus
the turns the template rules skipped, de-duplicated by norm hash, the newest CORPUS_CAP of each build. Its vectors
live in quotes_index.db, table machine_ref(hash, vec, ts, locator), embedded with facts_index's MiniLM path (by
import). The table only grows: a build adds the refs it has not embedded yet, so a turn judged against the refs
of an earlier run is judged against a superset later (a stored turn never loses its place; reconcile reports one
that a later ref would have caught as stored_then_near_machine).

For each candidate quote of NEAR_MIN_CHARS+ normalised characters, the max cosine to machine_ref decides:
  >= NEAR_SKIP_COS   skipped as `near-machine`, recorded in skipped_near_machine (candidate hash + locator, the
                     matched ref's hash + locator, the cosine), so every such skip can be traced by hand;
  >= NEAR_SOFT_COS   kept, with the soft score signal `near-machine-soft` (quotes_score);
  below              kept.
Shorter turns go by the rules only: a short line ("rebuild it") says too little for a vector to judge.

CPU: the corpus and the candidates are embedded inside quotes_sync's sync / reconcile, which run under the heavy
job lock with nice 19, cores 6,7 and the embedder capped at 2 threads, like facts_index.
"""
import random
import sqlite3
import time

from services.arturo import facts_index as fi
from services.arturo import quotes_sources as src
from services.arturo import quotes_store as qs

# Thresholds on MiniLM cosine. Starting points, to be tuned on the gate's hand audit (audit-knn): raise
# NEAR_SKIP_COS if more than 1 in 50 sampled skips turns out to be a real operator turn.
NEAR_SKIP_COS = 0.92
NEAR_SOFT_COS = 0.80
NEAR_MIN_CHARS = 40            # k-NN judges only turns this long (normalised); shorter ones go by the rules
CORPUS_CAP = 40000             # machine turns embedded per build, newest first
REF_CHARS = src.MACHINE_TEXT_CHARS
BATCH = 256

MACHINE_REASONS = src.MACHINE_REASONS       # see quotes_sources: which skip reasons are machine wording


def verdict(cos):
    if cos >= NEAR_SKIP_COS:
        return "skip"
    if cos >= NEAR_SOFT_COS:
        return "soft"
    return None


machine_text = src.machine_text


def corpus(rows):
    """(hash, ts, text, locator) rows -> one per hash (its newest copy), newest first, at most CORPUS_CAP."""
    best = {}
    for h, ts, text, loc in rows:
        if not h or not text:
            continue
        old = best.get(h)
        if old is None or (ts or "") > (old[1] or ""):
            best[h] = (h, ts, text, loc)
    out = sorted(best.values(), key=lambda r: (r[1] or "", r[0]), reverse=True)
    return out[:CORPUS_CAP]


class Refs:
    def __init__(self, hashes, mat, locators):
        self.hashes = hashes
        self.mat = mat
        self._loc = dict(zip(hashes, locators))

    def locator(self, h):
        return self._loc.get(h)


def _open(index_path, write):
    if write:
        from services.arturo import quotes_index  # noqa: PLC0415 — its schema holds machine_ref
        return quotes_index._open_rw(index_path)
    try:
        con = sqlite3.connect(f"file:{index_path}?mode=ro", uri=True, timeout=5.0)
        con.execute("SELECT 1 FROM machine_ref LIMIT 1")
        return con
    except sqlite3.Error:
        return None


def load_refs(index_path, rows, embed, write=True):
    """machine_ref after adding the corpus `rows` (hash, ts, text, locator) not embedded yet. write=False (the
    reconcile pass) embeds the missing ones in memory and writes nothing."""
    np = fi._np()
    con = _open(index_path, write)
    hashes, blobs, locs = [], [], []
    try:
        if con is not None:
            for h, v, loc in con.execute("SELECT hash, vec, locator FROM machine_ref ORDER BY hash"):
                hashes.append(h)
                blobs.append(v)
                locs.append(loc)
        have = set(hashes)
        new = [r for r in corpus(rows) if r[0] not in have]
        for i in range(0, len(new), BATCH):
            chunk = new[i:i + BATCH]
            vecs = [fi.to_blob(v) for v in embed([r[2] for r in chunk])]
            if write:
                with con:
                    con.executemany("INSERT OR IGNORE INTO machine_ref(hash, vec, ts, locator) VALUES (?, ?, ?, ?)",
                                    [(r[0], b, r[1], r[3]) for r, b in zip(chunk, vecs)])
            hashes.extend(r[0] for r in chunk)
            blobs.extend(vecs)
            locs.extend(r[3] for r in chunk)
    finally:
        if con is not None:
            con.close()
    mat = fi.from_blobs(blobs) if blobs else np.zeros((0, fi.DIM), dtype=np.float32)
    return Refs(hashes, mat, locs)


def nearest(refs, texts, embed):
    """[(max cosine, matched ref hash)] per text; (0.0, None) for a short text or when there are no refs."""
    np = fi._np()
    out = [(0.0, None)] * len(texts)
    if not len(refs.hashes):
        return out
    idx = [i for i, t in enumerate(texts) if len(qs.key_text(t)) >= NEAR_MIN_CHARS]
    for s in range(0, len(idx), BATCH):
        part = idx[s:s + BATCH]
        vecs = np.stack([np.frombuffer(fi.to_blob(v), dtype="<f4") for v in embed([texts[i] for i in part])])
        sims = vecs @ refs.mat.T
        best = sims.argmax(axis=1)
        for j, i in enumerate(part):
            out[i] = (round(float(sims[j, best[j]]), 6), refs.hashes[int(best[j])])
    return out


# --- the audit trail of k-NN skips --------------------------------------------------------------------------

def record_skips(index_path, rows):
    """rows: (candidate_hash, candidate_locator, ref_hash, ref_locator, cos). Idempotent."""
    if not rows:
        return
    from services.arturo import quotes_index  # noqa: PLC0415
    con = quotes_index._open_rw(index_path)
    try:
        with con:
            con.executemany("INSERT OR IGNORE INTO skipped_near_machine(candidate_hash, candidate_locator, ref_hash, "
                            "ref_locator, cos, decided_at) VALUES (?, ?, ?, ?, ?, ?)",
                            [tuple(r) + (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),) for r in rows])
    finally:
        con.close()


def _skips(index_path):
    con = _open(index_path, False)
    if con is None:
        return []
    try:
        return con.execute("SELECT candidate_locator, cos, ref_locator FROM skipped_near_machine "
                           "ORDER BY candidate_locator, candidate_hash").fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()


def skip_count(index_path):
    return len(_skips(index_path))


def audit_sample(index_path, n=50, seed=0):
    """n random k-NN skips as {candidate_locator, cos, ref_locator}: locators only, never text."""
    rows = _skips(index_path)
    pick = random.Random(seed).sample(rows, min(n, len(rows)))
    return [{"candidate_locator": a, "cos": c, "ref_locator": b} for a, c, b in pick]
