"""Fill and check the quotes store (plan step 2).

    python3 -m services.arturo.quotes_sync sync [--source cli|cli-day|voice|recording] [--max-rows N]
    python3 -m services.arturo.quotes_sync index [--max-rows N]
    python3 -m services.arturo.quotes_sync status
    python3 -m services.arturo.quotes_sync reconcile

`sync` is incremental and idempotent. Each source keeps per-file checkpoints (size and mtime), so an unchanged
transcript, day file or recording is not read again; quote ids are stable (C1), so a turn read twice is inserted
once (INSERT OR IGNORE); de-dup state is loaded from the store, so a copy found on a later run is still a copy.
Sources run in a fixed order (cli, cli-day, voice, recording): session-lost day rows are checked against the
transcript turns already kept. `--max-rows` stops after that many new quotes; the next sync picks up there.

`reconcile` re-reads every source from scratch with the same readers and the same de-dup, writes nothing, and
prints per source: raw rows seen, skipped by reason, de-dup merges by kind, how many of the expected quotes are
in the store, and `unexplained` = raw - skipped - merged - in_db, which must be 0 (also `missing` and `extra`).
Exit status 0 only when every source reconciles.

CPU (the host's shared-CPU rule): run as
    flock -w 3600 /tmp/heavy-job.lock nice -n 19 taskset -c 6,7 env OMP_NUM_THREADS=2 python3 -m ...
and every command lowers its own priority and pins to cores 6,7 as well (facts_index's _yield_cpu).
"""
import argparse
import json
import os
import sys
import time
from collections import Counter

from services.arturo import facts_index as fi
from services.arturo import quotes_link as ql
from services.arturo import quotes_sources as src
from services.arturo import quotes_store as qs

SOURCE_ORDER = qs.SOURCES               # cli, cli-day, voice, recording


def _reader(source, reg, checkpoint=None):
    if source == "cli":
        return src.CliReader(None, reg, checkpoint)
    if source == "cli-day":
        return src.CliDayReader(None, reg, checkpoint)
    if source == "voice":
        return src.VoiceReader(None, reg, checkpoint)
    if source == "recording":
        return src.RecordingReader(None, reg, checkpoint)
    raise ValueError(f"unknown source {source!r}")


def _checkpoints(con, source):
    return dict(con.execute("SELECT key, sig FROM checkpoints WHERE source = ?", (source,)))


class _Conv:
    """What one run learned about a conversation: its time bounds and, for title/text links, its text."""
    __slots__ = ("first", "last", "texts", "turn")

    def __init__(self, turn):
        self.first = self.last = turn.ts
        self.texts = []
        self.turn = turn

    def see(self, t):
        if t.ts and (self.first is None or t.ts < self.first):
            self.first = t.ts
        if t.ts and (self.last is None or t.ts > self.last):
            self.last = t.ts
        if t.conv_source in ("voice", "recording"):
            self.texts.append(t.text)


def _conv_row(t):
    meta = dict(t.conv_meta or {})
    return {"conv_id": t.conv_id, "source": t.conv_source, "source_ref": t.source_ref, "title": t.title,
            "started_at": t.ts, "ended_at": t.ts, "session_lost": t.session_lost, "meta": meta}


def _link(t, conv, reg):
    if t.source == "cli":
        return ql.link_cli(t.cwd, reg)
    if t.source == "cli-day":
        p, c, how = ql.link_cli("/" + str((t.conv_meta or {}).get("agent") or ""), reg)
        return p, c, ("seat" if how == "cwd" else how)
    return ql.link_text(t.title, conv.texts, reg)


def _finalize(con, convs, reg):
    for conv_id, conv in convs.items():
        widen = conv.first and conv.last
        if widen:
            qs.widen_bounds(con, conv_id, conv.first, conv.last)
        row = con.execute("SELECT project, company, link_how FROM conversations WHERE conv_id = ?",
                          (conv_id,)).fetchone()
        if row is None:
            continue
        project, company, how = row
        if how in (None, "none"):
            project, company, how = _link(conv.turn, conv, reg)
        qs.set_link(con, conv_id, project, company, how)


def _new_stats():
    return {"raw": 0, "skipped": Counter(), "merged": Counter(), "added": 0, "present": 0, "changed": 0,
            "unchanged_files": 0}


def _run_source(con, source, reg, dedup, max_rows, budget):
    """One source through reader -> de-dup -> store. Returns (stats, stopped_early)."""
    reader = _reader(source, reg, _checkpoints(con, source))
    st = _new_stats()
    convs = {}
    known = set()
    start_changes = con.total_changes
    cp_changes = 0
    stopped = False
    for item in reader:
        if isinstance(item, src.FileDone):
            _finalize(con, convs, reg)
            convs.clear()
            before = con.total_changes
            con.execute("INSERT INTO checkpoints(source, key, sig) VALUES (?, ?, ?) ON CONFLICT(source, key) "
                        "DO UPDATE SET sig = excluded.sig WHERE sig IS NOT excluded.sig",
                        (item.source, item.key, item.sig))
            cp_changes += con.total_changes - before
            con.commit()
            continue
        t = item
        kind = dedup.check(t)
        if kind:
            st["merged"][kind] += 1
            continue
        dedup.add(t)
        cid = t.conv_id
        if cid not in convs:
            convs[cid] = _Conv(t)
            if cid not in known:
                qs.add_conversation(con, _conv_row(t))
                known.add(cid)
        convs[cid].see(t)
        link = con.execute("SELECT project, company FROM conversations WHERE conv_id = ?", (cid,)).fetchone()
        added = qs.add_quote(con, {
            "quote_id": t.quote_id, "source": t.source, "turn_key": t.turn_key, "conv_id": cid, "seq": t.seq,
            "ts": t.ts, "speaker": t.speaker, "speaker_raw": t.speaker_raw, "speaker_how": t.speaker_how,
            "text": t.text, "locator": t.locator, "pasted": t.pasted, "meta": t.meta,
            "project": link[0] if link else None, "company": link[1] if link else None})
        if t.map_to and t.speaker_raw:
            qs.map_speaker(con, t.source_ref, t.speaker_raw, t.map_to, "alias")
        if added:
            st["added"] += 1
            budget[0] += 1
        else:
            st["present"] += 1
        if max_rows is not None and budget[0] >= max_rows:
            stopped = True
            break
    _finalize(con, convs, reg)
    con.commit()
    st["raw"], st["skipped"], st["unchanged_files"] = reader.raw, reader.skips, reader.unchanged
    st["changed"] = con.total_changes - start_changes - cp_changes
    return st, stopped


def _jsonable(st):
    return {k: (dict(sorted(v.items())) if isinstance(v, Counter) else v) for k, v in st.items()}


def sync(source=None, max_rows=None, db_path=None):
    """Read the sources into quotes.db. Returns {source: stats} for each source run."""
    reg = ql.Registry.load(qs.orchestra_dir())
    con = qs.open_db(db_path)
    try:
        dedup = src.Dedup.from_db(con)
        out, budget = {}, [0]
        for s in SOURCE_ORDER:
            if source and s != source:
                continue
            st, stopped = _run_source(con, s, reg, dedup, max_rows, budget)
            out[s] = _jsonable(st)
            if stopped:
                break
        with con:
            con.execute("INSERT INTO meta(key, value) VALUES ('synced_at', ?) ON CONFLICT(key) DO UPDATE SET "
                        "value = excluded.value", (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),))
        return out
    finally:
        con.close()


def reconcile(db_path=None):
    """Re-read every source from scratch (no writes) and check the store against it. See the module doc."""
    db_path = db_path or qs.default_db_path()
    reg = ql.Registry.load(qs.orchestra_dir())
    have = {}
    texts = {}
    rec_rows = []
    if os.path.exists(db_path):
        con = qs.open_ro(db_path)
        try:
            for qid, source, text, speaker, raw in con.execute(
                    "SELECT quote_id, source, text, speaker, speaker_raw FROM quotes"):
                have.setdefault(source, set()).add(qid)
                if source in ("cli", "cli-day"):
                    texts.setdefault(source, []).append(text)
                elif source == "recording":
                    rec_rows.append((speaker, raw))
        finally:
            con.close()
    dedup = src.Dedup()
    out = {}
    ok = True
    for s in SOURCE_ORDER:
        reader = _reader(s, reg)
        merged = Counter()
        expected = set()
        for item in reader:
            if isinstance(item, src.FileDone):
                continue
            kind = dedup.check(item)
            if kind:
                merged[kind] += 1
                continue
            dedup.add(item)
            expected.add(item.quote_id)
        stored = have.get(s, set())
        in_db = len(expected & stored)
        r = {"raw": reader.raw, "skipped": dict(sorted(reader.skips.items())), "merged": dict(sorted(merged.items())),
             "expected": len(expected), "in_db": in_db, "missing": len(expected - stored),
             "extra": len(stored - expected)}
        r["unexplained"] = r["raw"] - sum(r["skipped"].values()) - sum(r["merged"].values()) - in_db
        if s in ("cli", "cli-day"):
            r["machine_marked_stored"] = sum(1 for t in texts.get(s, ()) if src.text_skip_reason(t))
            ok = ok and r["machine_marked_stored"] == 0
        if s == "voice":
            r["raw_by_store"] = dict(sorted(reader.raw_by_store.items()))
        if s == "recording":
            r["recordings"] = dict(reader.recordings)
            r["speakers"] = {
                "mapped": sum(1 for sp, _ in rec_rows if sp is not None),
                "generic_null": sum(1 for sp, raw in rec_rows if sp is None and qs.is_generic(raw)),
                "named_unmatched_null": sum(1 for sp, raw in rec_rows
                                            if sp is None and raw and not qs.is_generic(raw))}
        ok = ok and r["unexplained"] == 0 and r["extra"] == 0 and r["missing"] == 0
        out[s] = r
    out["ok"] = ok
    return out


def status(db_path=None):
    db_path = db_path or qs.default_db_path()
    out = {"db": db_path, "db_exists": os.path.exists(db_path)}
    if out["db_exists"]:
        con = qs.open_ro(db_path)
        try:
            out["quotes"] = dict(con.execute("SELECT source, COUNT(*) FROM quotes GROUP BY source"))
            out["conversations"] = dict(con.execute("SELECT source, COUNT(*) FROM conversations GROUP BY source"))
            out["speaker_map"] = con.execute("SELECT COUNT(*) FROM speaker_map").fetchone()[0]
            row = con.execute("SELECT value FROM meta WHERE key = 'synced_at'").fetchone()
            out["synced_at"] = row[0] if row else None
        finally:
            con.close()
    from services.arturo import quotes_index  # noqa: PLC0415
    out["index"] = quotes_index.status(db_path)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="quotes_sync", description="quotes store: sync, index, status, reconcile")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync", help="read the sources into quotes.db (run under the heavy-job lock)")
    s.add_argument("--source", choices=SOURCE_ORDER, default=None)
    s.add_argument("--max-rows", type=int, default=None, help="stop after this many new quotes")
    i = sub.add_parser("index", help="embed + FTS-index quotes not yet indexed (run under the heavy-job lock)")
    i.add_argument("--max-rows", type=int, default=None)
    i.add_argument("--batch", type=int, default=256)
    sub.add_parser("status", help="rows per source, and the index's state")
    sub.add_parser("reconcile", help="re-read every source and check the store adds up (exit 1 if not)")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        print(json.dumps(status(), sort_keys=True))
        return 0
    os.environ.setdefault("OMP_NUM_THREADS", str(fi.BUILD_THREADS))
    fi._yield_cpu()
    t0 = time.time()
    if a.cmd == "sync":
        out = sync(a.source, a.max_rows)
    elif a.cmd == "index":
        from services.arturo import quotes_index  # noqa: PLC0415
        out = quotes_index.sync(max_rows=a.max_rows, batch=a.batch)
        out["wall_s"] = round(time.time() - t0, 1)
    else:
        out = reconcile()
        print(json.dumps(out, sort_keys=True))
        return 0 if out["ok"] else 1
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
