"""Fill and check the quotes store (plan step 2).

    python3 -m services.arturo.quotes_sync sync [--source cli|cli-day|voice|recording] [--max-rows N]
    python3 -m services.arturo.quotes_sync index [--max-rows N]
    python3 -m services.arturo.quotes_sync status
    python3 -m services.arturo.quotes_sync reconcile [--allow-scan]
    python3 -m services.arturo.quotes_sync audit-knn --n 50 --seed S
    python3 -m services.arturo.quotes_sync audit-skips --n 50 --seed S [--allow-scan]

reconcile and audit-skips read the transcripts through the scan cache a sync fills. When the cache cannot serve
(no store, other rules, or never built) they say so and exit 2 instead of a full rescan (~20-30 min, which belongs
under the heavy-job lock); --allow-scan parses anyway. A few live files changed since the last sync are parsed.

`sync` is incremental and idempotent. Each source keeps per-file checkpoints (size and mtime), so an unchanged
transcript, day file or recording is not read again; quote ids are stable (C1), so a turn read twice is inserted
once (INSERT OR IGNORE); de-dup state is loaded from the store, so a copy found on a later run is still a copy.
Sources run in a fixed order (cli, cli-day, voice, recording): session-lost day rows are checked against the
transcript turns already kept. `--max-rows` stops after that many new quotes; the next sync picks up there.

`reconcile` re-reads every source from scratch with the same readers and the same de-dup, writes nothing, and
prints per source: raw rows seen, skipped by reason, de-dup merges by kind, how many of the expected quotes are
in the store, and `unexplained` = raw - skipped - merged - in_db, which must be 0 (also `missing` and `extra`).
It also reports, per source, the redactions (turns, secrets), `stored_then_template` (turns stored before
their text became a template: never deleted, scored instead), the transcript horizon, and over the store the
machine_suspect histogram and how many by-elimination quotes have no score yet.
Exit status 0 only when every source reconciles.

The gate ruling (round 6): only explicit machine markers and in-conversation repeats SKIP a turn. A text
repeated across conversations or days, a near match to the machine corpus (k-NN) and a dev-seat origin only
SCORE it (quotes_score). audit-skips samples the text-rule skips, audit-knn the strong k-NN scores, for the
hand checks; both print locators only.

Round 2 rules (the CLI audit found machine text stored as the operator):
  - cli-day keeps only rows before the transcript horizon (the earliest transcript user turn seen, from the
    cli_seen table), and drops rows that cite, or repeat the text of, a transcript turn the CLI reader skipped.
  - template counts: a long text kept in 3+ conversations (or on 3+ days) across cli and cli-day. Corpus-wide
    (text_convs / text_days keep every run's); since round 6 a score signal only.
  - every text is redacted before its id is computed (quotes_redact), and every by-elimination quote is
    rescored after each sync (quotes_score).

CPU (the host's shared-CPU rule): run as
    flock -w 3600 /tmp/heavy-job.lock nice -n 19 taskset -c 6,7 env OMP_NUM_THREADS=2 python3 -m ...
and every command lowers its own priority and pins to cores 6,7 as well (facts_index's _yield_cpu).
"""
import argparse
import json
import os
import random
import sys
import time
from collections import Counter

from services.arturo import facts_index as fi
from services.arturo import quotes_budget as qb
from services.arturo import quotes_index
from services.arturo import quotes_link as ql
from services.arturo import quotes_near as qn
from services.arturo import quotes_score as qsc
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
        return ql.link_day_agent((t.conv_meta or {}).get("agent"), reg)
    return ql.link_text(t.title, conv.texts, reg)


def _finalize(con, convs, reg):
    for conv_id, conv in convs.items():
        if conv.first and conv.last:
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


# --- the CLI family: transcripts and day files are planned together -----------------------------------------

def _db_convs(con, hashes):
    """{text_hash: (conversations, days)} recorded by earlier runs, for the hashes given."""
    out = {}
    hs = list(hashes)
    for i in range(0, len(hs), 500):
        chunk = hs[i:i + 500]
        marks = ", ".join("?" * len(chunk))
        for h, c in con.execute(f"SELECT text_hash, conv_id FROM text_convs WHERE text_hash IN ({marks})", chunk):
            out.setdefault(h, (set(), set()))[0].add(c)
        for h, d in con.execute(f"SELECT text_hash, day FROM text_days WHERE text_hash IN ({marks})", chunk):
            out.setdefault(h, (set(), set()))[1].add(d)
    return out


class _CliPlan:
    """Read the transcripts and the day files, then decide before anything is stored:
      - every transcript user turn seen (skipped ones too) fixes the horizon and feeds the day-row de-dup;
      - day rows at or after the horizon are skipped (`after-horizon`), the transcripts hold that period;
      - de-dup verdicts, in reading order (transcripts first);
      - the template counts: a long text kept in TEMPLATE_MIN_CONVS+ conversations or on TEMPLATE_MIN_DAYS+ UTC
        days (this run plus text_convs / text_days). A SOFT score signal only (quotes_score), never a skip: the
        operator sends the same long instruction to several seats;
      - template-repeat: the same 40+ char text 4+ times in ONE conversation (a cron prompt in one day file):
        skipped, every copy;
      - near-machine (quotes_near): the machine corpus (explicit-marker machine turns only) is embedded into
        machine_ref FIRST, then every candidate of 40+ chars gets its max cosine to it. A SOFT score signal only,
        never a skip. write_refs=False (reconcile) embeds missing refs in memory only; near=False skips it."""

    def __init__(self, reg, dedup, want_cli, want_day, cp_cli=None, cp_day=None, db_convs=None, db_repeats=None,
                 embed=None, write_refs=False, index_path=None, cache=None, budget=qb.NO_BUDGET, near=True):
        self.budget = budget
        self.items = {"cli": [], "cli-day": []}
        self.readers = {}
        self.verdict = {}
        self.error = None
        self.seen = []
        if want_cli:
            r = src.CliReader(None, reg, cp_cli, cache=cache, budget=budget)
            self.items["cli"] = list(r)
            self.readers["cli"] = r
            self.seen = r.seen
            dedup.note_seen(r.seen)
        self.horizon = dedup.horizon
        if want_day:
            if self.horizon is None:
                self.error = "no transcript user turn seen yet: sync cli first (the horizon comes from it)"
            else:
                r = src.CliDayReader(None, reg, cp_day, horizon=self.horizon)
                self.items["cli-day"] = list(r)
                self.readers["cli-day"] = r
        convs = {}
        self.candidates = []
        for s in ("cli", "cli-day"):
            for t in self.items[s]:
                if not isinstance(t, src.Turn):
                    continue
                kind = dedup.check(t)
                if kind:
                    self.verdict[id(t)] = kind
                    continue
                dedup.add(t)
                keys = qsc.template_keys(t.text)
                if keys:
                    day = t.ts[:10] if t.ts else None
                    self.candidates.append((keys[0], keys[1], t.conv_id, day))
                    c, d = convs.setdefault(keys[0], (set(), set()))
                    c.add(t.conv_id)
                    if day:
                        d.add(day)
        earlier = db_convs(convs.keys()) if db_convs else {}
        none = (set(), set())
        self.templates = {h for h, (c, d) in convs.items()
                          if len(c | earlier.get(h, none)[0]) >= qsc.TEMPLATE_MIN_CONVS
                          or len(d | earlier.get(h, none)[1]) >= qsc.TEMPLATE_MIN_DAYS}

        self._repeats(db_repeats)
        self._near(embed, write_refs, index_path, near)

    def _kept(self):
        for s in ("cli", "cli-day"):
            for t in self.items[s]:
                if isinstance(t, src.Turn) and id(t) not in self.verdict:
                    yield t

    def _repeats(self, db_repeats):
        seen = {}
        self.repeat_rows = []
        for t in self._kept():
            if len(qs.key_text(t.text)) >= REPEAT_MIN_CHARS:
                k = (t.conv_id, qs.key_hash(t.text))
                seen.setdefault(k, set()).add(t.quote_id)
                self.repeat_rows.append((k[0], k[1], t.quote_id))
        earlier = db_repeats(seen.keys()) if db_repeats else {}
        self.repeats = {k for k, q in seen.items() if len(q | earlier.get(k, set())) >= REPEAT_MIN_TIMES}

    def _near(self, embed, write_refs, index_path, near):
        self.refs, self.near = qn.Refs([], None, []), {}
        if not near:
            return
        machine = list(self.readers["cli"].machine) if "cli" in self.readers else []
        cands = [t for t in self._kept() if not self.is_repeat(t)]
        embed = embed or _LazyEmbed()
        index_path = index_path or quotes_index.default_index_path()
        self.refs = qn.load_refs(index_path, machine, embed, write=write_refs, budget=self.budget)
        self.near = dict(zip((id(t) for t in cands),
                             qn.nearest(self.refs, [t.text for t in cands], embed, index_path=index_path,
                                        write=write_refs, budget=self.budget)))

    def is_template(self, t):
        keys = qsc.template_keys(t.text)
        return bool(keys) and keys[0] in self.templates

    def is_repeat(self, t):
        return (t.conv_id, qs.key_hash(t.text)) in self.repeats

    def near_of(self, t):
        return self.near.get(id(t), (0.0, None))


REPEAT_MIN_CHARS = 40          # a text this long (normalised) ...
REPEAT_MIN_TIMES = 4           # ... this many times in one conversation is a machine template (template-repeat)


class _LazyEmbed:
    """facts_index's MiniLM embedder, loaded on first use only (nothing to embed: no model load), 2 threads."""

    def __init__(self):
        self.fn = None

    def __call__(self, texts):
        if self.fn is None:
            self.fn = fi.fastembed_embedder(fi.BUILD_THREADS)
        return self.fn(texts)


def _db_repeats(con, keys):
    out = {}
    for conv, h in keys:
        out[(conv, h)] = {r[0] for r in con.execute(
            "SELECT quote_id FROM conv_text_turns WHERE conv_id = ? AND text_hash = ?", (conv, h))}
    return out


def _store(con, source, items, reader, decide, reg, max_rows, budget, clock=qb.NO_BUDGET):
    """Items (Turns and FileDone marks) -> the store. `decide(turn)` returns ("merge", kind), ("skip", reason),
    or ("keep", None). Returns (stats, stopped_early)."""
    st = _new_stats()
    extra_skips = Counter()
    convs = {}
    known = set()
    start_changes = con.total_changes
    cp_changes = 0
    stopped = False
    for item in items:
        if isinstance(item, src.FileDone):
            _finalize(con, convs, reg)
            convs.clear()
            before = con.total_changes
            con.execute("INSERT INTO checkpoints(source, key, sig) VALUES (?, ?, ?) ON CONFLICT(source, key) "
                        "DO UPDATE SET sig = excluded.sig WHERE sig IS NOT excluded.sig",
                        (item.source, item.key, item.sig))
            cp_changes += con.total_changes - before
            con.commit()
            clock.check(f"store-{source}")
            continue
        t = item
        what, why = decide(t)
        if what == "merge":
            st["merged"][why] += 1
            continue
        if what == "skip":
            extra_skips[why] += 1
            continue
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
    st["raw"], st["unchanged_files"] = reader.raw, reader.unchanged
    st["skipped"] = reader.skips + extra_skips
    st["changed"] = con.total_changes - start_changes - cp_changes
    return st, stopped


def _stream_decider(dedup):
    def decide(t):
        kind = dedup.check(t)
        if kind:
            return "merge", kind
        dedup.add(t)
        return "keep", None
    return decide


def _jsonable(st):
    return {k: (dict(sorted(v.items())) if isinstance(v, Counter) else v) for k, v in st.items()}


def _exists(con, qid):
    return con.execute("SELECT 1 FROM quotes WHERE quote_id = ?", (qid,)).fetchone() is not None


def sync(source=None, max_rows=None, db_path=None, embed=None, max_minutes=None, clock=None):
    """Read the sources into quotes.db, then rescore. Returns {source: stats} for each source run.

    max_minutes: stop cleanly at the next batch boundary after that long (everything finished is committed: the
    scan cache, machine refs, candidate vectors, stored files and their checkpoints); the result then carries
    "stopped": "time-budget" and the phase it stopped in, and the next run resumes from there."""
    reg = ql.Registry.load(qs.orchestra_dir())
    con = qs.open_db(db_path)
    budget = qb.Budget(max_minutes, clock)
    out = {}
    try:
        return _sync(con, reg, source, max_rows, embed, budget, out)
    except qb.TimeBudget as e:
        con.commit()
        out.update(stopped="time-budget", phase=e.phase)
        return out
    finally:
        con.close()


def _sync(con, reg, source, max_rows, embed, budget, out):
    dedup = src.Dedup.from_db(con)
    want = [s for s in SOURCE_ORDER if not source or s == source]
    clock, budget, stopped = budget, [0], False
    if "cli" in want or "cli-day" in want:
        index_path = quotes_index.default_index_path()
        plan = _CliPlan(reg, dedup, "cli" in want, "cli-day" in want, _checkpoints(con, "cli"),
                        _checkpoints(con, "cli-day"), lambda hs: _db_convs(con, hs),
                        lambda ks: _db_repeats(con, ks), embed, True, index_path,
                        cache=src.ScanCache(con, reg), budget=clock)
        con.commit()
        with con:
            con.executemany("INSERT OR IGNORE INTO cli_seen(uuid, raw_hash, ts, skipped) VALUES (?, ?, ?, ?)",
                            [(u, h, ts, int(sk)) for u, h, ts, sk in plan.seen])
            qsc.note_candidates(con, plan.candidates)
            con.executemany("INSERT OR IGNORE INTO conv_text_turns(conv_id, text_hash, quote_id) VALUES (?, ?, ?)",
                            plan.repeat_rows)

        def decide(t):
            kind = plan.verdict.get(id(t))
            if kind:
                return "merge", kind
            if plan.is_repeat(t) and not _exists(con, t.quote_id):
                return "skip", "template-repeat"
            cos, ref = plan.near_of(t)                       # scored, never skipped (the gate ruling)
            if cos >= qn.NEAR_SOFT_COS:
                con.execute("INSERT INTO quote_near(quote_id, max_cos, ref_hash, ref_locator) VALUES (?, ?, ?, ?) "
                            "ON CONFLICT(quote_id) DO UPDATE SET max_cos = excluded.max_cos, ref_hash = "
                            "excluded.ref_hash, ref_locator = excluded.ref_locator WHERE max_cos IS NOT "
                            "excluded.max_cos OR ref_hash IS NOT excluded.ref_hash",
                            (t.quote_id, cos, ref, plan.refs.locator(ref)))
            return "keep", None
        for s in ("cli", "cli-day"):
            if s not in want or stopped:
                continue
            if s == "cli-day" and plan.error:
                out[s] = {"error": plan.error}
                continue
            st, stopped = _store(con, s, plan.items[s], plan.readers[s], decide, reg, max_rows, budget,
                                 clock)
            out[s] = _jsonable(st)
    for s in ("voice", "recording"):
        if s not in want or stopped:
            continue
        st, stopped = _store_stream(con, s, reg, dedup, max_rows, budget, clock)
        out[s] = _jsonable(st)
    qsc.rescore(con, reg)
    with con:
        con.execute("INSERT INTO meta(key, value) VALUES ('synced_at', ?) ON CONFLICT(key) DO UPDATE SET "
                    "value = excluded.value", (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),))
    return out


def _store_stream(con, source, reg, dedup, max_rows, budget, clock=qb.NO_BUDGET):
    reader = _reader(source, reg, _checkpoints(con, source))
    return _store(con, source, reader, reader, _stream_decider(dedup), reg, max_rows, budget, clock)


def _redaction(turns):
    n = [t.meta.get("redacted", 0) for t in turns if t.meta.get("redacted")]
    return {"turns": len(n), "secrets": sum(n)}


def reconcile(db_path=None, embed=None, use_cache=True, allow_scan=False):
    """Re-read every source from scratch (no writes) and check the store against it. See the module doc."""
    db_path = db_path or qs.default_db_path()
    reg = ql.Registry.load(qs.orchestra_dir())
    have, texts, rec_rows = {}, {}, []
    hist, unscored = qsc.histogram(None), 0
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
            hist = qsc.histogram(con)
            unscored = con.execute("SELECT COUNT(*) FROM quotes q LEFT JOIN quote_scores s USING (quote_id) "
                                   "WHERE q.speaker_how = 'by-elimination' AND s.quote_id IS NULL").fetchone()[0]
        finally:
            con.close()
    dedup = src.Dedup()
    cache_con, cache = (_cache_for_pass(db_path, reg, allow_scan) if use_cache else (None, None))
    try:
        plan = _CliPlan(reg, dedup, True, True, embed=embed, write_refs=False, cache=cache)
    finally:
        if cache_con is not None:
            cache_con.close()
    near_hist = {">=0.92": 0, "[0.8,0.92)": 0, "<0.8": 0}
    out, ok = {}, plan.error is None
    for s in SOURCE_ORDER:
        stored = have.get(s, set())
        merged, skipped, expected, kept = Counter(), Counter(), set(), []
        then_repeat = 0
        near_kept = soft = 0
        if s in ("cli", "cli-day"):
            reader = plan.readers.get(s)
            items = plan.items[s]
        else:
            reader = _reader(s, reg)
            items = reader
        for item in items:
            if isinstance(item, src.FileDone):
                continue
            if s in ("cli", "cli-day"):
                kind = plan.verdict.get(id(item))
                if not kind and plan.is_repeat(item):
                    if item.quote_id not in stored:
                        skipped["template-repeat"] += 1
                        continue
                    then_repeat += 1                  # stored before its conversation repeated it: scored instead
                if not kind:
                    cos = plan.near_of(item)[0]
                    near_hist[">=0.92" if cos >= qn.NEAR_SKIP_COS else "[0.8,0.92)" if cos >= qn.NEAR_SOFT_COS
                              else "<0.8"] += 1
                    near_kept += int(qn.verdict(cos) == "strong")
                    soft += int(qn.verdict(cos) == "soft")
            else:
                kind = dedup.check(item)
                if not kind:
                    dedup.add(item)
            if kind:
                merged[kind] += 1
                continue
            expected.add(item.quote_id)
            kept.append(item)
        if reader is not None:
            skipped = reader.skips + skipped
        in_db = len(expected & stored)
        r = {"raw": reader.raw if reader else 0, "skipped": dict(sorted(skipped.items())),
             "merged": dict(sorted(merged.items())), "expected": len(expected), "in_db": in_db,
             "missing": len(expected - stored), "extra": len(stored - expected), "redacted": _redaction(kept)}
        r["unexplained"] = r["raw"] - sum(r["skipped"].values()) - sum(r["merged"].values()) - in_db
        if s in ("cli", "cli-day"):
            r["stored_then_repeat"] = then_repeat
            r["near_machine_kept"] = near_kept
            r["near_machine_soft_kept"] = soft
            r["machine_marked_stored"] = sum(1 for t in texts.get(s, ()) if src.text_skip_reason(t))
            ok = ok and r["machine_marked_stored"] == 0
        if s == "cli":
            r["horizon"] = plan.horizon
        if s == "cli-day" and plan.error:
            r["error"] = plan.error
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
    out["machine_suspect"] = hist
    out["near_machine"] = {"kept_cos": near_hist, "refs": len(plan.refs.hashes),
                           "knn_scored_strong": qn.near_count(db_path),
                           "skip_cos": qn.NEAR_SKIP_COS, "soft_cos": qn.NEAR_SOFT_COS}
    out["unscored"] = unscored
    out["ok"] = ok and unscored == 0
    return out


class CacheMiss(Exception):
    """The scan cache cannot serve a read-only pass; the report says how much would be parsed instead."""

    def __init__(self, report):
        super().__init__(report["error"])
        self.report = report


def scan_allowance(files):
    """Transcript files a read-only pass may still parse itself: the few live sessions that changed since the
    last sync. More than this means the cache does not serve (no store, other rules, or never built)."""
    return max(SCAN_MISS_MIN, int(files * SCAN_MISS_FRACTION))


SCAN_MISS_MIN = 50
SCAN_MISS_FRACTION = 0.02


def _cache_for_pass(db_path, reg, allow_scan):
    """(open read-only store or None, ScanCache or None) for reconcile / audit-skips. Raises CacheMiss when the
    cache cannot serve and allow_scan is False: a full transcript scan is ~20-30 min and belongs under the
    heavy-job lock, never in an audit run by hand."""
    con = qs.open_ro(db_path) if os.path.exists(db_path) else None
    cache = src.ScanCache(con, reg, write=False) if con is not None else None
    if not allow_scan:
        files, hits = cache.coverage() if cache is not None else (src.CliReader(None, reg)._count_files(), 0)
        if files and (hits == 0 or files - hits > scan_allowance(files)):
            if con is not None:
                con.close()
            raise CacheMiss({"error": "scan cache cannot serve this pass: run a sync first (it fills the cache) "
                                      "or pass --allow-scan to parse the transcripts",
                             "files": files, "cache_hits": hits})
    return con, cache


def audit_skips(n=50, seed=0, db_path=None, allow_scan=False):
    """N random CLI / session-lost turns skipped by a TEXT rule (quotes_sources.TEXT_RULE_SKIPS: the skip rows and
    template-repeat; not the structural skips), as {reason, locator}: never text. For the hand check that no
    skipped turn is the operator's own words. Reads through the scan cache; embeds nothing."""
    db_path = db_path or qs.default_db_path()
    reg = ql.Registry.load(qs.orchestra_dir())
    con, cache = _cache_for_pass(db_path, reg, allow_scan)
    try:
        dedup = src.Dedup.from_db(con) if con is not None else src.Dedup()
        plan = _CliPlan(reg, dedup, True, True, near=False, cache=cache)
        stored = {r[0] for r in con.execute("SELECT quote_id FROM quotes")} if con is not None else set()
    finally:
        if con is not None:
            con.close()
    rows = []
    for s in ("cli", "cli-day"):
        r = plan.readers.get(s)
        if r is not None:
            rows.extend(r.skip_log)
    rows.extend(("template-repeat", t.locator) for t in plan._kept()
                if plan.is_repeat(t) and t.quote_id not in stored)
    rows = sorted(set(rows), key=lambda x: (x[1], x[0]))
    pick = random.Random(seed).sample(rows, min(n, len(rows)))
    return [{"reason": a, "locator": b} for a, b in pick]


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
    out["index"] = quotes_index.status(db_path)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="quotes_sync",
                                 description="quotes store: sync, index, status, reconcile, audits")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync", help="read the sources into quotes.db (run under the heavy-job lock)")
    s.add_argument("--source", choices=SOURCE_ORDER, default=None)
    s.add_argument("--max-rows", type=int, default=None, help="stop after this many new quotes")
    s.add_argument("--max-minutes", type=float, default=None,
                   help="stop cleanly at the next batch boundary after this long; the next run resumes")
    i = sub.add_parser("index", help="embed + FTS-index quotes not yet indexed (run under the heavy-job lock)")
    i.add_argument("--max-rows", type=int, default=None)
    i.add_argument("--batch", type=int, default=256)
    sub.add_parser("status", help="rows per source, and the index's state")
    r = sub.add_parser("reconcile", help="re-read every source and check the store adds up (exit 1 if not)")
    r.add_argument("--allow-scan", action="store_true", help="parse transcripts the scan cache cannot serve")
    k = sub.add_parser("audit-knn", help="N random quotes the k-NN scored strong: locators and cosine only")
    k.add_argument("--n", type=int, default=50)
    k.add_argument("--seed", type=int, default=0)
    k2 = sub.add_parser("audit-skips", help="N random CLI turns skipped by a text rule: reason and locator only")
    k2.add_argument("--n", type=int, default=50)
    k2.add_argument("--seed", type=int, default=0)
    k2.add_argument("--allow-scan", action="store_true", help="parse transcripts the scan cache cannot serve")
    a = ap.parse_args(argv)
    if a.cmd == "audit-knn":
        print(json.dumps(qn.audit_sample(None, a.n, a.seed), sort_keys=True))
        return 0
    if a.cmd in ("audit-skips", "reconcile"):
        try:
            if a.cmd == "audit-skips":
                print(json.dumps(audit_skips(a.n, a.seed, allow_scan=a.allow_scan), sort_keys=True))
                return 0
            os.environ.setdefault("OMP_NUM_THREADS", str(fi.BUILD_THREADS))
            fi._yield_cpu()
            out = reconcile(allow_scan=a.allow_scan)
        except CacheMiss as e:
            print(json.dumps(e.report, sort_keys=True))
            return 2
        print(json.dumps(out, sort_keys=True))
        return 0 if out["ok"] else 1
    if a.cmd == "status":
        print(json.dumps(status(), sort_keys=True))
        return 0
    os.environ.setdefault("OMP_NUM_THREADS", str(fi.BUILD_THREADS))
    fi._yield_cpu()
    t0 = time.time()
    if a.cmd == "sync":
        out = sync(a.source, a.max_rows, max_minutes=a.max_minutes)
        out["wall_s"] = round(time.time() - t0, 1)
        print(json.dumps(out, sort_keys=True))
        return 1 if any(isinstance(v, dict) and "error" in v for v in out.values()) else 0
    out = quotes_index.sync(max_rows=a.max_rows, batch=a.batch)            # a.cmd == "index"
    out["wall_s"] = round(time.time() - t0, 1)
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
