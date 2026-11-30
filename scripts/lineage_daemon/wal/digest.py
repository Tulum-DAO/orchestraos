"""Deterministic `wal digest` renderer (spec §3.3, DP-1/DP-4). NO LLM anywhere.

Green (a FRESH successor with full context headroom) reads this brief and drills
into `body_ref`s as needed — inverting the fatal allocation where the saturated
predecessor did the comprehension.

SAFETY (the centerpiece — the WAL is a contagion vector; the court glitch spreads
by IMITATION of ingested model-voice text):
  * CLASS defense (signature-independent): model-voice bodies are NEVER resolved
    into the digest. `response`/`thinking` render as STRUCTURAL rows (seq + kind +
    the structural summary, no content). `tool_call` renders as a STRUCTURED row
    (name + result-status) — its raw args are never resolved. So model-voice can
    never appear verbatim in any layer, by construction.
  * WORLD-OUTPUT drill: only `tool_result`/`file_mod` (world output, not model
    voice) may surface body content, and only AFTER passing the scrub boundary.
  * SCRUB boundary (known-instance defense): every text fragment placed in the
    digest passes `scrub(text) -> (clean, contaminated)`; a final full-text scrub
    pass guarantees ZERO occurrences of a detected signature. A tripped scrub sets
    `contaminated=true` and hard-excludes the offending span (records its seq).

Layers (§3.3): (a) mission refs (static prompts/<root>.md), (b) decision timeline
(prompt/response structural rows), (c) working-set (file_mod/git paths+shas),
(d) in-flight tail (last N tool_call/tool_result).

DP-4: the digest is capped at 30% of the runtime ceiling (deterministic token
estimate). On overflow it truncates in fixed priority — retain mission > working
> timeline > in-flight-tail; drop the lowest priority (tail) oldest-first — and
records `truncated=true` + the dropped seqs so Green can still drill via body_ref.
"""

DIGEST_CAP_FRACTION = 0.30
#: Token program A5 (gm msg_ba6cd899, 2026-11-30): an absolute ceiling under the 30% cap. 34 of 194 hydrates in a
#: week sat at the 30% cap (240K tokens, ~960 KB), almost all of it the shared tree's git-status noise.
DIGEST_MAX_TOKENS = 25_000
#: At most this many file_mod rows stay individual; the rest are counted per (status, two-level dir).
WORKING_FILE_ROWS = 200
#: A (status, dir) group this large is shown as one count row even under the row cap.
_COLLAPSE_MIN = 5
DEFAULT_TAIL_N = 20
_TOOL_RESULT_PREVIEW = 200


def _noop_scrub(text):
    return text, False


def _est_tokens(text):
    # deterministic char/4 heuristic (no LLM/model call in the loop)
    return len(text) // 4


# drop-rank: higher = dropped first. mission never dropped.
_RANK_MISSION = 0
_RANK_WORKING = 1
_RANK_TIMELINE = 2
_RANK_TAIL = 3


def render_digest(store, lineage_root, *, since_seq=0, ceiling_tokens=800_000,
                  tail_n=DEFAULT_TAIL_N, resolve_body=None, scrub=None,
                  mission_ref=None):
    scrub = scrub or _noop_scrub
    events = [r for r in store.events(lineage_root) if r["seq"] > since_seq]

    contaminated = False
    dropped_spans = []
    # each line: (rank, seq, text)
    lines = []

    def _scrub_add(rank, seq, text):
        nonlocal contaminated
        clean, tripped = scrub(text)
        if tripped:
            contaminated = True
            dropped_spans.append(seq)
            lines.append((rank, seq, f"[{seq}] <contaminated span excluded>"))
        else:
            lines.append((rank, seq, clean))

    # (a) mission refs — static file pointers, never model-voice content
    mission = mission_ref or f"prompts/{lineage_root}.md"
    lines.append((_RANK_MISSION, 0, f"MISSION {mission}"))

    # (b) decision timeline — prompt/response STRUCTURAL only (no body resolve)
    for r in events:
        if r["kind"] in ("prompt", "response"):
            _scrub_add(_RANK_TIMELINE, r["seq"],
                       f"[{r['seq']}] {r['kind']} {r['summary'] or ''}".rstrip())

    # (c) working set — file_mod/git summaries carry paths/shas (world refs), compacted (A5): a shared tree's
    # thousands of deletions become one count row per directory, so they cannot crowd out the timeline.
    for seq, text in _compact_working([r for r in events if r["kind"] in ("file_mod", "git")]):
        _scrub_add(_RANK_WORKING, seq, text)

    # (d) in-flight tail — last N tool_call/tool_result
    tail_events = [r for r in events
                   if r["kind"] in ("tool_call", "tool_result")][-tail_n:]
    for r in tail_events:
        if r["kind"] == "tool_call":
            # STRUCTURED row: name (from summary) only; raw args never resolved
            _scrub_add(_RANK_TAIL, r["seq"],
                       f"[{r['seq']}] TOOL {r['summary'] or '?'}")
        else:  # tool_result = WORLD OUTPUT: scrub the FULL body, THEN truncate
            body = ""
            if resolve_body and r["body_ref"]:
                body = resolve_body(r["body_ref"]) or ""
            clean, tripped = scrub(body)   # scrub full body, not the preview
            if tripped:
                contaminated = True
                dropped_spans.append(r["seq"])
                lines.append((_RANK_TAIL, r["seq"],
                              f"[{r['seq']}] <contaminated span excluded>"))
            else:
                lines.append((_RANK_TAIL, r["seq"],
                              f"[{r['seq']}] RESULT "
                              f"{clean[:_TOOL_RESULT_PREVIEW]}".rstrip()))

    truncated = False
    cap = min(int(ceiling_tokens * DIGEST_CAP_FRACTION), DIGEST_MAX_TOKENS)

    def _full(ls):
        return _render_text(ls, lineage_root, since_seq, contaminated, True)

    # DP-4: drop lowest priority (highest rank) oldest-first until the FULL
    # rendered digest is within the cap; mission is never dropped. The drop order is a pure function of
    # (rank, seq), so it is computed once and the number of drops is found by binary search: same lines,
    # same bytes as dropping one at a time, O(log n) renders instead of O(n) (the overlay's 2026-09-18 fix).
    drop_order = sorted(
        (i for i, (rank, _, _) in enumerate(lines) if rank != _RANK_MISSION),
        key=lambda i: (-lines[i][0], lines[i][1]))

    def _after(k):
        if not k:
            return lines
        gone = set(drop_order[:k])
        return [ln for i, ln in enumerate(lines) if i not in gone]

    if _est_tokens(_full(lines)) > cap:
        lo, hi = 0, len(drop_order)
        while lo < hi:
            mid = (lo + hi) // 2
            if _est_tokens(_full(_after(mid))) > cap:
                lo = mid + 1
            else:
                hi = mid
        dropped_spans.extend(lines[i][1] for i in drop_order[:lo])
        lines = _after(lo)
        truncated = lo > 0

    text = _render_text(lines, lineage_root, since_seq, contaminated, truncated)
    # belt-and-suspenders: a final full-text scrub guarantees ZERO signature
    # occurrences in the emitted digest regardless of which layer produced them.
    text, final_tripped = scrub(text)
    if final_tripped:
        contaminated = True

    return {
        "lineage_root": lineage_root,
        "since_seq": since_seq,
        "max_seq": store.max_seq(),
        "contaminated": contaminated,
        "truncated": truncated,
        "dropped_spans": sorted(set(dropped_spans)),
        "text": text,
    }


def _dir2(path):
    parts = [p for p in path.split("/") if p]
    return "/".join(parts[:2]) if len(parts) > 1 else (parts[0] if parts else "")


def _compact_working(rows):
    """[(seq, text)] for the working-set rows, in seq order (token program A5).

    git: the first and the last row of the delta, plus one count row for the ones between.
    file_mod: a (status, two-level dir) group of _COLLAPSE_MIN or more rows becomes ONE row
    `[first..last] file_mod D state/agent-handoffs/* xN`; the rest stay individual, newest
    WORKING_FILE_ROWS of them, and anything older is one count row. A small working set is unchanged."""
    out = []
    gits = [r for r in rows if r["kind"] == "git"]
    for r in gits[:1] + (gits[-1:] if len(gits) > 1 else []):
        out.append((r["seq"], f"[{r['seq']}] git {r['summary'] or ''}".rstrip()))
    if len(gits) > 2:
        out.append((gits[-2]["seq"], f"[{gits[1]['seq']}..{gits[-2]['seq']}] git HEAD x{len(gits) - 2} more"))
    fmods = [r for r in rows if r["kind"] == "file_mod"]
    groups = {}
    for r in fmods:
        status, _, path = (r["summary"] or "").strip().partition(" ")
        groups.setdefault((status, _dir2(path.strip())), []).append(r)
    single = []
    for (status, d), rs in groups.items():
        if len(rs) >= _COLLAPSE_MIN and len(fmods) > WORKING_FILE_ROWS:
            out.append((rs[-1]["seq"],
                        f"[{rs[0]['seq']}..{rs[-1]['seq']}] file_mod {status} {d}/* x{len(rs)}"))
        else:
            single.extend(rs)
    single.sort(key=lambda r: r["seq"])
    older, keep = single[:-WORKING_FILE_ROWS], single[-WORKING_FILE_ROWS:]
    for r in keep:
        out.append((r["seq"], f"[{r['seq']}] file_mod {r['summary'] or ''}".rstrip()))
    if older:
        out.append((older[-1]["seq"], f"[{older[0]['seq']}..{older[-1]['seq']}] file_mod x{len(older)} older rows "
                                      f"(counts only; drill via the WAL)"))
    out.sort(key=lambda t: t[0])
    return out


def _render_text(lines, lineage_root, since_seq, contaminated, truncated):
    out = [f"# WAL DIGEST {lineage_root} (since_seq={since_seq})",
           f"contaminated={contaminated} truncated={truncated}"]
    for rank, section in ((_RANK_MISSION, "MISSION"),
                          (_RANK_TIMELINE, "TIMELINE"),
                          (_RANK_WORKING, "WORKING-SET"),
                          (_RANK_TAIL, "IN-FLIGHT-TAIL")):
        rows = [t for rk, _, t in lines if rk == rank]
        if rows:
            out.append(f"## {section}")
            out.extend(rows)
    return "\n".join(out)
