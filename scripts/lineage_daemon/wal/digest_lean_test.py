"""RED-first: a green's hydrate is not drowned by the shared tree's git-status noise (token program A5).

Measured 2026-11-30: 34 of 194 hydrates in a week sat at the DP-4 cap (30% of 800K tokens, ~960 KB). One
was 963 KB, of which 953 KB was 12,829 `file_mod D state/...` / `D queue/...` rows (the shared tree's
deletions, not the seat's work). Because WORKING-SET outranks TIMELINE in the drop order, the noise pushed
the decision timeline out entirely. Fix under test: runs of file_mod rows collapse to one count row per
(status, two-level dir); at most WORKING_FILE_ROWS rows stay individual; git HEAD runs keep first + last;
and the cap is min(30% of the ceiling, DIGEST_MAX_TOKENS).
"""
from lineage_daemon.wal.store import WalStore
from lineage_daemon.wal.digest import (render_digest, DIGEST_MAX_TOKENS, WORKING_FILE_ROWS)

ROOT = "orchestra-builder"


def _store(tmp_path):
    return WalStore(str(tmp_path / "l.db"))


def _ev(store, kind, summary):
    return store.append(ts=0.0, lineage_root=ROOT, generation=127, sid="sid", runtime="claude", kind=kind,
                        summary=summary, body_ref="p:0", source_path="p", source_off=0, integrity="h")


def _noisy(store):
    _ev(store, "prompt", "text (40 chars)")
    _ev(store, "response", "text (300 chars)")
    for d, n in (("state/agent-handoffs", 4278), ("queue/processed", 3499), ("queue/pocket-inbox", 1437),
                 ("state/uploads", 681), ("state/clients", 350)):
        for i in range(n):
            _ev(store, "file_mod", f" D {d}/f{i:05d}.json")
    _ev(store, "file_mod", " M scripts/lineage_daemon/wal/digest.py")      # the seat's own edit
    for i in range(107):
        _ev(store, "git", f"HEAD {i:012x} build/rotation-engine-phase0")
    _ev(store, "prompt", "text (12 chars)")
    _ev(store, "response", "text (90 chars)")
    _ev(store, "tool_call", "Bash")


def test_tree_noise_collapses_and_the_timeline_survives(tmp_path):
    store = _store(tmp_path)
    _noisy(store)
    d = render_digest(store, ROOT, ceiling_tokens=800_000)
    text = d["text"]
    assert len(text.encode()) <= 100_000, len(text.encode())
    assert "## TIMELINE" in text                                         # gm: TIMELINE present
    assert "file_mod D state/agent-handoffs/* x4278" in text            # one count row per dir
    assert "scripts/lineage_daemon/wal/digest.py" in text               # the seat's own edit stays visible
    assert text.count(" file_mod ") <= WORKING_FILE_ROWS + 10
    assert "000000000000" in text and f"{106:012x}" in text             # git: first and last HEAD
    assert "git HEAD x105 more" in text
    assert "TOOL Bash" in text                                           # the tail survives too


def test_cap_is_the_smaller_of_30_percent_and_the_absolute_ceiling(tmp_path):
    store = _store(tmp_path)
    for i in range(30_000):
        _ev(store, "tool_call", f"Bash command number {i} with some padding text to fill the digest")
    d = render_digest(store, ROOT, ceiling_tokens=800_000, tail_n=30_000)
    assert d["truncated"] is True
    assert len(d["text"]) // 4 <= DIGEST_MAX_TOKENS


def test_a_small_working_set_is_unchanged(tmp_path):
    store = _store(tmp_path)
    _ev(store, "file_mod", "M src/App.swift")
    _ev(store, "file_mod", "M src/Other.swift")
    _ev(store, "git", "HEAD abc123def456 main")
    text = render_digest(store, ROOT)["text"]
    assert "[1] file_mod M src/App.swift" in text and "[2] file_mod M src/Other.swift" in text
    assert "[3] git HEAD abc123def456 main" in text


def test_hydrate_keeps_the_capsule_byte_for_byte_and_the_timeline(tmp_path):
    """gm msg_ba6cd899: the green's hydrate shrinks, TIMELINE is present, and the conversation capsule is
    untouched byte-for-byte (it is built over the full WAL, outside the digest)."""
    from lineage_daemon.wal import hydrate_green as H
    from lineage_daemon.wal import continue_capsule as CC
    store = _store(tmp_path)
    _noisy(store)
    got = []
    rb = lambda ref: ""  # noqa: E731 — deterministic prompt bodies
    H.hydrate_green(ROOT, f"{ROOT}-g128", since_seq=0, wal_dir=str(tmp_path), store=store, resolve_body=rb,
                    deliver_fn=lambda root, alias, text, iv=None, cap=None: got.append((text, cap)))
    text, cap = got[0]
    want = CC.build_continue_capsule(store, ROOT, resolve_body=rb, scrub=H.court_scrub, prompt_n=3, checkpoint=None)
    banner = CC.render_capsule_banner(want)
    assert cap == want
    assert text.startswith(banner + "\n\n")
    digest_part = text[len(banner) + 2:]
    assert "## TIMELINE" in digest_part and len(digest_part.encode()) <= 100_000
