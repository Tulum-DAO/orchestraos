"""machine_suspect: how likely a by-elimination quote is machine text after all (plan step 2, round 2).

The hard rules (CLI_SKIP, template-repeat) skip a turn before it is stored. These are SOFT signals: none skips a
turn, they only score it, 0..1, so a reader can filter (quotes_store.search(max_suspect=...)) and the gate's hand
audit can look at the high end first. By the gate ruling (round 6) the cross-conversation template and the k-NN
are soft signals too: the operator sends the same long instruction to several seats, and a near match to a
machine line is evidence, not proof. Quotes are immutable, so the score lives in its own mutable
table, quote_scores(quote_id, machine_suspect, rules JSON, scored_at), and every sync rescores every quote whose
speaker_how is 'by-elimination'. A turn that only became a template after it was stored is caught here.

score = 1 - prod(1 - weight) over the rules that fired; `rules` keeps their names, in table order.
"""
import json
import os
import re

from services.arturo import quotes_store as qs

TEMPLATE_MIN_CHARS = 60        # a normalised text this long ...
TEMPLATE_MIN_CONVS = 3         # ... seen identically in this many conversations, or on this many UTC days,
TEMPLATE_MIN_DAYS = 3          # is a machine template (a daily cron prompt can sit in one conversation)

# (rule, weight, kind, pattern): kind "match" = re.match on the text, "search" = anywhere in it.
TEXT_RULES = (
    ("shouty-lead", 0.35, "match", re.compile(r"[A-Z][A-Z0-9 _-]{6,}[:(=]")),
    ("fleet-path", 0.4, "search", None),          # built by _fleet_path_rx(): this checkout's data dir + env
    ("seat-name", 0.25, "search", re.compile(r"-gen\d+|-g\d+\b|-dev\b")),
    ("report-lead", 0.4, "match", re.compile(r"(?:README|PR|Commit|Merged|Landed|Done|Fixed|Shipped|Deployed)\b"
                                             r".{0,40}\b(?:updated|landed|merged|deployed|implemented)\b")),
    # test-harness probes: "reply/respond with exactly ...", "call/use/invoke the <Tool> tool", "this is a UI /
    # gateway / canary test", and a bare ping or pong
    ("harness", 0.6, "search", re.compile(
        r"\A\s*(?:ping|pong)[\s.!?]*\Z"
        r"|\b(?:reply|respond)\s+with\s+(?:exactly|only|just)\b"
        r"|\b(?:call|use|invoke)\s+the\s+[\w-]+\s+tool\b"
        r"|\bthis\s+is\s+an?\s+(?:ui|gateway|canary)\s+test\b", re.IGNORECASE)),
)
LONG_CHARS = 1500
WEIGHTS = {name: w for name, w, _, _ in TEXT_RULES}


def _fleet_path_rx():
    """Fleet paths in a turn: the agent-message temp files, the message tool, the data dir's own name and any
    extra paths in QUOTES_FLEET_PATHS (comma-separated). Built at run time so no machine path ships in code."""
    parts = ["/tmp/agent-", "msg_store.py", qs.orchestra_dir().name + "/"]
    parts += [p.strip() for p in os.environ.get("QUOTES_FLEET_PATHS", "").split(",") if p.strip()]
    return re.compile("|".join(re.escape(p) for p in parts if p and p != "/"))
WEIGHTS.update({"long": 0.3, "near-template": 0.5, "template": 0.5, "template-repeat": 0.9,
                "near-machine": 0.6, "near-machine-soft": 0.5, "seat-tier": 0.3})
RULE_ORDER = [n for n, _, _, _ in TEXT_RULES] + ["long", "near-template", "template", "template-repeat",
                                                 "near-machine", "near-machine-soft", "seat-tier"]
NEAR_SKIP_COS = 0.92           # = quotes_near.NEAR_SKIP_COS: the strong k-NN signal (named for its old role)
NEAR_SOFT_COS = 0.80           # = quotes_near.NEAR_SOFT_COS (kept here so the score has no model imports)
REPEAT_MIN_TIMES = 4           # = quotes_sync.REPEAT_MIN_TIMES


def template_keys(text):
    """(text hash, 60-char-prefix hash) of a text long enough to count as a template, else None. Hashed through
    quotes_store.key_text, so redaction placeholders do not split one template into several."""
    norm = qs.key_text(text)
    if len(norm) < TEMPLATE_MIN_CHARS:
        return None
    return qs.key_hash(text), qs.norm_hash(norm[:TEMPLATE_MIN_CHARS])


def score_text(text, text_convs=0, prefix_convs=0, near_cos=0.0, repeat=False, dev_seat=False):
    """(score, rule names) for one text, given how many conversations (or days) hold the same text / the same
    prefix, its max cosine to the machine corpus (quotes_near), whether its conversation holds it 4+ times
    (stored before that was so), and whether it was typed into a dev seat (quotes_link.seat_tier)."""
    fired = []
    for name, _, kind, rx in TEXT_RULES:
        if rx is None:
            rx = _fleet_path_rx()
        if (rx.match(text) if kind == "match" else rx.search(text)):
            fired.append(name)
    if len(text) > LONG_CHARS:
        fired.append("long")
    if text_convs >= TEMPLATE_MIN_CONVS:
        fired.append("template")
    elif prefix_convs >= TEMPLATE_MIN_CONVS:
        fired.append("near-template")
    if repeat:
        fired.append("template-repeat")
    if near_cos >= NEAR_SKIP_COS:
        fired.append("near-machine")
    elif near_cos >= NEAR_SOFT_COS:
        fired.append("near-machine-soft")
    if dev_seat:
        fired.append("seat-tier")
    fired.sort(key=RULE_ORDER.index)
    keep = 1.0
    for name in fired:
        keep *= 1.0 - WEIGHTS[name]
    return round(1.0 - keep, 6), fired


def note_candidates(con, rows):
    """Record (text_hash, prefix_hash, conv_id, day) for long turns: the corpus-wide counts the template rule
    uses. `day` may be None (no timestamp)."""
    rows = [tuple(r) + (None,) * (4 - len(r)) for r in rows]
    con.executemany("INSERT OR IGNORE INTO text_convs(text_hash, conv_id) VALUES (?, ?)",
                    [(t, c) for t, _, c, _ in rows])
    con.executemany("INSERT OR IGNORE INTO text_days(text_hash, day) VALUES (?, ?)",
                    [(t, d) for t, _, _, d in rows if d])
    con.executemany("INSERT OR IGNORE INTO prefix_convs(prefix_hash, conv_id) VALUES (?, ?)",
                    [(p, c) for _, p, c, _ in rows])


def conv_counts(con, text_hashes=None):
    """{text_hash: number of conversations} (all, or only for the hashes given)."""
    if text_hashes is None:
        return dict(con.execute("SELECT text_hash, COUNT(*) FROM text_convs GROUP BY text_hash"))
    out = {}
    hs = list(text_hashes)
    for i in range(0, len(hs), 500):
        chunk = hs[i:i + 500]
        out.update(con.execute(f"SELECT text_hash, COUNT(*) FROM text_convs WHERE text_hash IN "
                               f"({', '.join('?' * len(chunk))}) GROUP BY text_hash", chunk))
    return out


def _dev_convs(con, reg):
    """conv_ids typed into a dev seat: a CLI session by its working directory, a session-lost day by its agent."""
    if reg is None:
        return set()
    from services.arturo import quotes_link as ql  # noqa: PLC0415
    out = set()
    for conv_id, meta, lost in con.execute("SELECT conv_id, meta, session_lost FROM conversations WHERE source = 'cli'"):
        m = json.loads(meta or "{}")
        tier = ql.day_agent_tier(m.get("agent"), reg) if lost else ql.seat_tier_for_cwd(m.get("cwd"), reg)
        if tier == "dev":
            out.add(conv_id)
    return out


def rescore(con, reg=None):
    """Score every by-elimination quote; write only rows whose score or rules changed. Returns rows written.
    `reg` (quotes_link.Registry) enables the seat-tier signal."""
    texts = {h: n for h, n in con.execute("SELECT text_hash, COUNT(*) FROM text_convs GROUP BY text_hash "
                                          "HAVING COUNT(*) >= ?", (TEMPLATE_MIN_CONVS,))}
    for h, _ in con.execute("SELECT text_hash, COUNT(*) FROM text_days GROUP BY text_hash HAVING COUNT(*) >= ?",
                            (TEMPLATE_MIN_DAYS,)):
        texts.setdefault(h, TEMPLATE_MIN_CONVS)          # a template by days counts as one here
    prefixes = {h: n for h, n in con.execute("SELECT prefix_hash, COUNT(*) FROM prefix_convs GROUP BY prefix_hash "
                                             "HAVING COUNT(*) >= ?", (TEMPLATE_MIN_CONVS,))}
    repeats = set(con.execute("SELECT conv_id, text_hash FROM conv_text_turns GROUP BY conv_id, text_hash "
                              "HAVING COUNT(*) >= ?", (REPEAT_MIN_TIMES,)))
    near = dict(con.execute("SELECT quote_id, max_cos FROM quote_near"))
    dev = _dev_convs(con, reg)
    have = {q: (s, r) for q, s, r in con.execute("SELECT quote_id, machine_suspect, rules FROM quote_scores")}
    writes = []
    for qid, conv, text in con.execute("SELECT quote_id, conv_id, text FROM quotes "
                                       "WHERE speaker_how = 'by-elimination'"):
        keys = template_keys(text)
        tc = texts.get(keys[0], 0) if keys else 0
        pc = prefixes.get(keys[1], 0) if keys else 0
        score, rules = score_text(text, tc, pc, near.get(qid, 0.0), (conv, qs.key_hash(text)) in repeats,
                                  conv in dev)
        rj = json.dumps(rules)
        old = have.get(qid)
        if old is None or old[1] != rj or abs(old[0] - score) > 1e-9:
            writes.append((qid, score, rj))
    con.executemany("INSERT INTO quote_scores(quote_id, machine_suspect, rules, scored_at) VALUES "
                    "(?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) ON CONFLICT(quote_id) DO UPDATE SET "
                    "machine_suspect = excluded.machine_suspect, rules = excluded.rules, scored_at = excluded.scored_at",
                    writes)
    con.commit()
    return len(writes)


def histogram(con):
    """machine_suspect buckets over the scored quotes: 0, (0,0.3], (0.3,0.6], (0.6,1]."""
    out = {"0": 0, "(0,0.3]": 0, "(0.3,0.6]": 0, "(0.6,1]": 0}
    for (s,) in (con.execute("SELECT machine_suspect FROM quote_scores") if con is not None else ()):
        out["0" if s <= 0 else "(0,0.3]" if s <= 0.3 else "(0.3,0.6]" if s <= 0.6 else "(0.6,1]"] += 1
    return out
