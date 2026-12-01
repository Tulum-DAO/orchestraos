"""Synthetic fixtures for the quotes tests (plan step 2). Every name, id and line here is made up.

Nothing in this module reads a real transcript, recording or state file: each builder writes into the directory
the test hands it (a pytest tmp_path), and `world()` points every quotes env var at that directory.
"""
import json
import sqlite3
from pathlib import Path


def uid(n):
    """A visibly synthetic uuid (mostly zeros), so no scanner can mistake it for a real session or message id."""
    return f"00000000-0000-4000-8000-{n:012d}"


def cli_row(text, n, session=None, ts="2026-10-01T10:00:00.000Z", cwd="/work/seats/bluebird-dev", **extra):
    """One transcript user row. `text` may be a str or a content list."""
    row = {"type": "user", "uuid": uid(n), "sessionId": session or uid(9000), "timestamp": ts, "cwd": cwd,
           "isSidechain": False, "userType": "external",
           "message": {"role": "user", "content": text}}
    row.update(extra)
    return row


def write_jsonl(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for r in rows:
            f.write((r if isinstance(r, str) else json.dumps(r)) + "\n")
    return path


def cli_file(root, project_dir, session, rows):
    return write_jsonl(Path(root) / project_dir / f"{session}.jsonl", rows)


def day_row(text, ts="2026-08-01T10:00:00.000Z", agent="seat-a", surface="cli", actor="operator", **extra):
    r = {"ts": ts, "surface": surface, "agent": agent, "actor": actor, "kind": "prompt", "text": text}
    r.update(extra)
    return r


def make_threads_db(path, threads, turns):
    """threads: [(id, title)]; turns: [(thread_id, seq, role, content, ts_epoch)]."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', created REAL NOT NULL, "
                "updated REAL NOT NULL, turns INTEGER NOT NULL DEFAULT 0, snippet TEXT NOT NULL DEFAULT '')")
    con.execute("CREATE TABLE turns (thread_id TEXT NOT NULL, seq INTEGER NOT NULL, role TEXT NOT NULL, "
                "content TEXT NOT NULL, ts REAL NOT NULL, PRIMARY KEY (thread_id, seq))")
    con.executemany("INSERT INTO threads(id, title, created, updated) VALUES (?, ?, 0, 0)", threads)
    con.executemany("INSERT INTO turns VALUES (?, ?, ?, ?, ?)", turns)
    con.commit()
    con.close()
    return path


def make_recording(root, slug, recording_id, segments, title="Weekly sync", created_at="2026-10-02T15:00:00Z",
                   diarized=True):
    d = Path(root) / slug
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({"recording_id": recording_id, "title": title,
                                             "created_at": created_at, "diarized": diarized}))
    (d / "transcript.json").write_text(json.dumps({
        "recordingId": recording_id, "recordingTitle": title,
        "transcriptSegments": [{"start": s, "end": e, "speaker": sp, "text": t} for s, e, sp, t in segments]}))
    return d


def make_registry(orchestra_dir, projects=None, clients=None, people=None, agents=None):
    """projects: {slug: {"aliases": [...], "agents": [...], "pm": ..., "team": [...]}}; clients: [slug];
    people: {slug: {...}}; agents: the fleet registry's {id: {"cwd": ..., "parent": ...}}."""
    k = Path(orchestra_dir) / "state" / "knowledge"
    k.mkdir(parents=True, exist_ok=True)
    (k / "projects.json").write_text(json.dumps(projects or {}))
    (k / "people.json").write_text(json.dumps(people or {}))
    (Path(orchestra_dir) / "registry.json").write_text(json.dumps({"agents": agents or {}}))
    for c in clients or []:
        cd = Path(orchestra_dir) / "state" / "clients" / c
        cd.mkdir(parents=True, exist_ok=True)
        (cd / "client.json").write_text(json.dumps({"slug": c}))


# A fake embedder for the near-machine check and the index: a bag of words over hashed buckets, where words that
# mean the same thing share a bucket, so a paraphrase embeds like the original. Never the real model.
CONCEPT = {"regenerate": "rebuild", "rebuilding": "rebuild", "nightly": "nightly", "daily": "nightly",
           "summary": "report", "reports": "report", "kindly": "please"}
_FAKE_STOP = set("a an the and or but if of to in on at by for with from is are was were be it this that then "
                 "you your me my we our".split())


def fake_vec(text, dim=384):
    import hashlib
    import numpy as np
    v = np.zeros(dim, dtype=np.float32)
    for w in "".join(c.lower() if c.isalnum() else " " for c in text).split():
        w = CONCEPT.get(w, w)
        if len(w) < 3 or w in _FAKE_STOP:
            continue
        v[int(hashlib.sha1(w.encode()).hexdigest(), 16) % dim] += 1.0
    if not v.any():
        v[0] = 1.0
    return v / np.linalg.norm(v)


def fake_embed(texts):
    return [fake_vec(t) for t in texts]


def world(tmp_path, monkeypatch):
    """Point every quotes env var at tmp_path and return the paths. Nothing outside tmp_path is read or written,
    and the real embedding model is never loaded: facts_index's embedder factory returns fake_embed."""
    od = tmp_path / "orch"
    paths = {"orch": od, "cli": tmp_path / "cli-projects", "day": tmp_path / "day-files",
             "rec": tmp_path / "recordings", "db": od / "state" / "brain" / "quotes.db",
             "index": od / "state" / "brain" / "quotes_index.db",
             "threads": od / "state" / "arturo" / "threads.db",
             "log_a": od / "state" / "unified-conversation.jsonl",
             "log_b": od / "state" / "arturo" / "unified-conversation.jsonl"}
    for p in ("orch", "cli", "day", "rec"):
        paths[p].mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ORCHESTRA_DIR", str(od))
    monkeypatch.setenv("QUOTES_CLI_ROOT", str(paths["cli"]))
    monkeypatch.setenv("QUOTES_DAY_ROOT", str(paths["day"]))
    monkeypatch.setenv("QUOTES_RECORDINGS_ROOT", str(paths["rec"]))
    monkeypatch.setenv("QUOTES_OPERATOR", "op-one")
    monkeypatch.setenv("QUOTES_OPERATOR_ALIASES", "Op One,the boss")
    make_registry(od)
    from services.arturo import facts_index
    monkeypatch.setattr(facts_index, "fastembed_embedder", lambda threads: fake_embed)
    return paths
