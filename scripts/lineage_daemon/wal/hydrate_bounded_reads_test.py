"""gm swap 12-01: gm's WAL holds 2.26 M events for its root; the final-cut hydrate materialised the whole
history four times and was cut by the beat's 600 s cap on every gm swap. The hydrate now reads bounded
slices (count, delta, last writer sid, the capsule's recent window) and must give the SAME result as the
full scan, fast on a big WAL."""
import sys
import time

sys.path.insert(0, "scripts")
from lineage_daemon.wal import hydrate_green  # noqa: E402
from lineage_daemon.wal.store import WalStore  # noqa: E402

ROOT = "gm"


def _fill(store, n, prompt_every=500, start=0):
    rows = []
    for i in range(start, start + n):
        if i % prompt_every == 0:
            rows.append((i, ROOT, 150, "s150", "claude", "prompt", "text", f"t.jsonl:{i}", "t.jsonl"))
        elif i % 7 == 0:
            rows.append((i, ROOT, 150, "s150", "claude", "tool_call", "Edit", None, "x"))
        else:
            rows.append((i, ROOT, 150, "s150", "claude", "file_mod", f" M f{i % 50}.py", f"git:/r#f{i % 50}.py", "x"))
    store._conn.executemany(
        "INSERT INTO wal_events (ts, lineage_root, generation, sid, runtime, kind, summary, body_ref, source_path)"
        " VALUES (?,?,?,?,?,?,?,?,?)", rows)
    store._conn.commit()


class _FullScanOnly:
    """The same store with the bounded readers hidden: the old full-scan path."""

    def __init__(self, store):
        self._s = store

    def events(self, root=None):
        return self._s.events(root)

    def max_seq(self):
        return self._s.max_seq()


def _resolve(ref):
    return f"directive {ref}"


def _hydrate(store, tmp_path, since):
    sink = []
    hydrate_green.hydrate_green(ROOT, "gm-g151", since_seq=since, wal_dir=str(tmp_path), store=store,
                                deliver_fn=lambda r, a, t, iv=None, cap=None: sink.append((t, iv, cap)),
                                resolve_body=_resolve)
    return sink[-1]


def test_bounded_and_full_scan_give_the_same_hydrate(tmp_path):
    store = WalStore(str(tmp_path / "gm.db"))
    _fill(store, 20_000)
    since = 15_000
    (t1, iv1, c1) = _hydrate(store, tmp_path / "a", since)
    (t2, iv2, c2) = _hydrate(_FullScanOnly(store), tmp_path / "b", since)
    assert t1 == t2
    assert iv1 == iv2
    # artifact_refs is the one capsule field that may differ: the full scan deduped file_mods by FIRST
    # occurrence over all history, the window by first occurrence in the recent tail. The hydrate text never
    # renders it (render_capsule_banner(artifacts=False)), so the text above is byte-identical either way.
    assert {k: v for k, v in c1.items() if k != "artifact_refs"} == \
        {k: v for k, v in c2.items() if k != "artifact_refs"}
    assert c1["directives"] and c1["artifact_refs"]


def test_recent_window_keeps_the_last_prompts_and_events(tmp_path):
    store = WalStore(str(tmp_path / "gm.db"))
    _fill(store, 20_000, prompt_every=2_000)          # 10 prompts in all: fewer than min_prompts
    assert len(store.recent_window(ROOT)) == 20_000   # so the whole root comes back
    store2 = WalStore(str(tmp_path / "gm2.db"))
    _fill(store2, 50_000, prompt_every=100)           # 500 prompts
    w = store2.recent_window(ROOT, min_events=5_000, min_prompts=20)
    assert len(w) == 5_000 and w[-1]["seq"] == store2.max_seq()
    assert sum(1 for r in w if r["kind"] == "prompt") >= 20
    assert store2.last_writer_sid(ROOT) == "s150"
    assert store2.count_since(ROOT, 49_000) == len(store2.events_since(ROOT, 49_000)) == 1_000


def test_a_big_wal_hydrates_fast(tmp_path):
    store = WalStore(str(tmp_path / "gm.db"))
    _fill(store, 300_000)
    t = time.time()
    (text, iv, cap) = _hydrate(store, tmp_path / "c", 295_000)
    took = time.time() - t
    assert len(iv["events"]) == 5_000 and cap["directives"]
    assert took < 5, f"hydrate took {took:.1f}s on a 300k-event WAL"   # gm msg_2243e21a bar


def test_working_set_keeps_first_seen_order_and_is_linear():
    """probe._working_set_from_events: same first-seen order as before, but a set for membership (the list scan
    per event made gm's 99k-event delta with ~13k distinct paths take 127 s)."""
    from lineage_daemon.wal.probe import _working_set_from_events
    ev = [{"kind": "file_mod", "body_ref": f"git:/r#p{i % 40_000}"} for i in range(120_000)]
    ev.insert(0, {"kind": "file_mod", "body_ref": "git:/r#p39999"})
    t = time.time()
    ws = _working_set_from_events(ev)
    assert ws[0] == "p39999" and ws[1] == "p0" and len(ws) == 40_000
    assert time.time() - t < 2


def test_a_big_root_with_few_prompts_stays_bounded(tmp_path):
    store = WalStore(str(tmp_path / "gm.db"))
    _fill(store, 50_000, prompt_every=10 ** 9, start=1)       # no prompts at all
    assert len(store.recent_window(ROOT)) == 5_000
    store._conn.execute("INSERT INTO wal_events (ts, lineage_root, generation, sid, runtime, kind, summary, "
                        "body_ref, source_path) VALUES (1, ?, 150, 's150', 'claude', 'prompt', 'text', 't:p', 't')",
                        (ROOT,))
    store._conn.commit()                                      # one prompt, after 50k events
    w = store.recent_window(ROOT)
    assert len(w) == 5_000 and w[-1]["kind"] == "prompt"   # bounded, not the whole 50k root
