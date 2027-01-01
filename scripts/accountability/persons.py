"""The person spine: one person_key per real person, so everything with one person rolls up to them.

gm design 2027-01-01 (docs DESIGN_person-briefs-consolidation, step 2). `obligations.person` is free
text from calls and messages ("Dana", "Dana Reyes", "Dana Reyz"); this module maps every spelling
to ONE canonical key and keeps the mapping in the register:

  * person_alias(alias_key -> person_key): a spelling that always means that person. ledger.person_key()
    consults it, so every writer and reader (intake, postcall, stakes, peer API) lands on the canonical
    key without changing a call site.
  * person_resolution: one row per obligation whose person was rewritten (old and new name, the rule,
    when), so any merge can be undone row by row.
  * unattributed_queue: rows still under "someone you mentioned" after the context pass (the call's
    speakers, the message sender); they wait for ONE questionnaire, never a card each.

Merges are PROPOSED first (propose(), read-only) and applied only on gm's OK (apply(), backup first).
Never merged: the pairs in NEVER_MERGE, and any bare first name that more than one person carries.
The owner's own names (OWNER_NAMES, set in private config) and "you"/"me" are never a counterpart.
Aliases always point at a root (chains are flattened, a cycle is refused); undo pins the row so the
next sweep leaves it, and unalias() removes a key merge and puts its rows back.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from . import ledger
except ImportError:  # run as a script
    import ledger  # type: ignore

SCHEMA = """
CREATE TABLE IF NOT EXISTS person_alias (
  alias_key    TEXT PRIMARY KEY,
  person_key   TEXT NOT NULL,
  display_name TEXT NOT NULL,
  person_id    TEXT,
  rule         TEXT NOT NULL,
  at           INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS person_resolution (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  obligation_id TEXT NOT NULL,
  old_person    TEXT NOT NULL,
  old_key       TEXT NOT NULL,
  new_person    TEXT NOT NULL,
  new_key       TEXT NOT NULL,
  rule          TEXT NOT NULL,
  at            INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS person_placement (
  obligation_id TEXT PRIMARY KEY,
  via_key       TEXT NOT NULL,
  third_party   INTEGER NOT NULL DEFAULT 1,
  rule          TEXT NOT NULL,
  at            INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS person_never_merge (
  a_key  TEXT NOT NULL,
  b_key  TEXT NOT NULL,
  at     INTEGER NOT NULL,
  source TEXT NOT NULL DEFAULT 'explicit',   -- explicit (a ruling) | unalias (only "stop folding key-wide")
  PRIMARY KEY (a_key, b_key)
);
CREATE TABLE IF NOT EXISTS person_note (
  person_key TEXT PRIMARY KEY,
  role       TEXT NOT NULL,
  source     TEXT NOT NULL,
  at         INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS person_pin (
  obligation_id TEXT PRIMARY KEY,
  person_key    TEXT NOT NULL,
  at            INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS unattributed_queue (
  obligation_id TEXT PRIMARY KEY,
  candidates    TEXT NOT NULL DEFAULT '[]',
  tried         TEXT NOT NULL DEFAULT '',
  at            INTEGER NOT NULL
);
"""

# Pairs that must never merge live in the register (person_never_merge), not in this public code:
# `python3 -m accountability.persons never-merge "<name a>" "<name b>"`.
NEVER_MERGE: set = set()
_POSSESSIVE = re.compile(r"^\s*[^\s'’‘ʼ`]+['’‘ʼ`]s\b", re.I)   # "Dana's assistant", "Dana’s lawyer"
_SELF = {"you", "me"}   # the owner's own names come from OWNER_NAMES (private config), never from code
# "[00:04] Dana Reyes: ..." (transcript.json text) or "**Dana Reyes** _[00:04]_" (transcript.md)
_SPEAKER_LINE = re.compile(r"^(?:\[\d{1,2}:\d{2}(?::\d{2})?\]\s*([^:\[\]*]{1,60}):"
                           r"|\*\*([^*\n]{1,60})\*\*\s*_\[\d)", re.M)
_GENERIC_SPEAKER = re.compile(r"^(speaker|unknown|participant|guest|person)([\s_-]*\d+)?$", re.I)
RECORDINGS = "~/pocket-recordings"


def ensure(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA)
    if "source" not in {r[1] for r in con.execute("PRAGMA table_info(person_never_merge)")}:
        ledger._add_column(con, "person_never_merge", "source", "TEXT NOT NULL DEFAULT 'explicit'")
    if "prior" not in {r[1] for r in con.execute("PRAGMA table_info(person_resolution)")}:
        # what the rewrite replaced besides the name (placement, queue entry), so undo restores it all
        ledger._add_column(con, "person_resolution", "prior", "TEXT")


def _owner_keys() -> set:
    keys = {ledger.raw_key(n) for n in os.environ.get("OWNER_NAMES", "").split(",")} - {""}
    if not keys:   # fail closed: without them the owner would be read as a counterpart
        raise RuntimeError("OWNER_NAMES is not set (comma-separated owner name spellings, private config)")
    return _SELF | keys


def unattributed(key: str) -> bool:
    k = key or ""
    return not k or k == ledger.raw_key(ledger.UNKNOWN_PERSON) or k == "someone" or k.startswith("someone ")


# --------------------------------------------------------------------------- the people DB index

def _display(p: Dict[str, Any]) -> str:
    """The name a brief shows: the people DB name, or its longest multi-word alias when the name is one word."""
    name = (p.get("name") or "").strip()
    if len(name.split()) > 1:
        return name
    multi = sorted((a.strip() for a in p.get("aliases") or [] if len(a.split()) > 1), key=len, reverse=True)
    return multi[0] if multi else name


def people_index(people: Iterable[Dict[str, Any]]) -> Tuple[Dict[str, Dict], Dict[str, List[Dict]], Dict[str, Dict]]:
    """(by_key, claims, by_phone). by_key: canonical key -> {display, person_id, relationship};
    claims: spelling key -> [canonical entries naming it]; by_phone: last 10 digits -> entry."""
    by_key: Dict[str, Dict] = {}
    claims: Dict[str, List[Dict]] = {}
    by_phone: Dict[str, Dict] = {}
    for p in people:
        if p.get("merged_into") or not (p.get("name") or "").strip():
            continue
        disp = _display(p)
        e = {"person_key": ledger.raw_key(disp), "display": disp, "person_id": p.get("id"),
             "relationship": p.get("relationship")}
        by_key.setdefault(e["person_key"], e)
        for n in {p.get("name") or "", disp, *(p.get("aliases") or [])}:
            k = ledger.raw_key(n)
            if k and e not in claims.setdefault(k, []):
                claims[k].append(e)
        digits = re.sub(r"\D", "", p.get("phone") or "")
        if len(digits) >= 10:
            by_phone[digits[-10:]] = e
    return by_key, claims, by_phone


def _never(a: str, b: str, con: Optional[sqlite3.Connection] = None, explicit_only: bool = False) -> bool:
    """Read fresh every time, from the operation's own connection: a pair another process just added
    must stop this process's next merge (no cache to go stale)."""
    pair = frozenset({a, b})
    if pair in NEVER_MERGE:
        return True
    own = con is None
    try:
        if own:
            con = sqlite3.connect(f"file:{ledger.db_path()}?mode=ro", uri=True, timeout=5)
        sql = "SELECT 1 FROM person_never_merge WHERE ((a_key=? AND b_key=?) OR (a_key=? AND b_key=?))"
        if explicit_only:
            sql += " AND source='explicit'"
        hit = con.execute(sql, (a, b, b, a)).fetchone()
        return hit is not None
    except sqlite3.Error:
        return False
    finally:
        if own and con is not None:
            con.close()


def _chain(con, key: str) -> str:
    """"dee -> dana -> dana reyes": the links from `key` up to its root."""
    out, seen = [key], {key}
    while True:
        r = con.execute("SELECT person_key FROM person_alias WHERE alias_key=?", (out[-1],)).fetchone()
        if not r or r[0] in seen:
            return " -> ".join(out)
        out.append(r[0])
        seen.add(r[0])


def never_merge(a: str, b: str, path: Optional[str] = None) -> List[str]:
    """Record two people that must never share a key (e.g. two different people with one first name).
    When one spelling resolves through the other, the lower spelling's own link is taken out (unalias, rows
    moved back) so one person is never left split across two briefs. Two spellings that only meet at
    a shared person (Dana -> Dana Reyes <- Dee) are refused with ValueError naming both chains: which of
    them is the wrong merge is the caller's call (`unalias`), never a guess from argument order.
    Returns the links cut ("dana -> dana reyes")."""
    ka, kb = ledger.raw_key(a), ledger.raw_key(b)
    if ka == kb:
        raise ValueError(f"refused: {a!r} and {b!r} are one spelling")
    con = ledger.connect(path)
    ensure(con)
    cut: List[str] = []
    try:
        with con:
            con.execute("BEGIN IMMEDIATE")
            # first, so the rows _unalias re-links below respect it (a refusal rolls it back)
            # a ruling outranks an earlier unalias record of the same pair (either order): it becomes explicit
            con.execute("UPDATE person_never_merge SET source='explicit' WHERE (a_key=? AND b_key=?)"
                        " OR (a_key=? AND b_key=?)", (ka, kb, kb, ka))
            con.execute("INSERT OR IGNORE INTO person_never_merge (a_key, b_key, at) VALUES (?,?,?)",
                        (ka, kb, int(time.time())))
            ra, rb = _root(con, ka), _root(con, kb)
            if ra is not None and ra == rb and ka != kb:
                if kb in _below(con, ka):
                    lo, hi = kb, ka
                elif ka in _below(con, kb):
                    lo, hi = ka, kb
                else:
                    raise ValueError(f"refused: {a!r} and {b!r} are one person through separate links "
                                     f"({_chain(con, ka)}; {_chain(con, kb)}); unalias the wrong one")
                up = con.execute("SELECT person_key FROM person_alias WHERE alias_key=?", (lo,)).fetchone()[0]
                cut.append(f"{lo} -> {up}")   # the lower spelling's own link: what sits above it stays
                _unalias(con, lo, record_never=False)
    finally:
        con.close()
    reset_cache()
    return cut


# --------------------------------------------------------------------------- proposals (read-only)

def _register_keys(con: sqlite3.Connection) -> Dict[str, Dict[str, int]]:
    out: Dict[str, Dict[str, int]] = {}
    marks = ",".join("?" * len(ledger.OPEN_STATUSES))
    for r in con.execute(f"SELECT person_key, count(*) n, sum(status IN ({marks})) o FROM obligations"
                         " GROUP BY person_key", ledger.OPEN_STATUSES):
        out[r[0]] = {"rows": r[1], "open": r[2] or 0}
    return out


def key_proposals(con: sqlite3.Connection, people: Iterable[Dict[str, Any]]) -> Dict[str, List[Dict]]:
    """Key-wide merges: every row under alias_key moves to person_key.
    high   = the people DB names this spelling for exactly one person (name, alias or phone);
    medium = a lone first name (or transcription variant) whose only full-name holder in the register
             and the people DB is that person; gm confirms these.
    ambiguous = a spelling more than one person carries: resolved per row, never key-wide."""
    by_key, claims, by_phone = people_index(people)
    reg = _register_keys(con)
    owner = _owner_keys()
    out: Dict[str, List[Dict]] = {"high": [], "medium": [], "ambiguous": []}
    full_names = {k for k in set(reg) | set(claims) if len(k.split()) > 1 and not unattributed(k)}
    # "Dana's assistant" keys as "dana s assistant": told apart from a real "Dana S." by the written name
    possessive = {ledger.raw_key(person) for (person,) in con.execute("SELECT person FROM obligations")
                  if _POSSESSIVE.match(person or "")}

    def holders_of(first: str) -> List[str]:
        """The distinct people whose full name starts with this first name (register + people DB), less
        any recorded as never-merge with the bare name ("lee" is never Lee Varna)."""
        hs = {f for f in full_names if f.split()[0] == first and f not in possessive}
        canon = {(claims[h][0]["person_key"] if len(claims.get(h, [])) == 1 else h) for h in hs}
        canon = {_root(con, c) or c for c in canon}      # "Dana M Reyes" aliased to "Dana Reyes" is one person
        return sorted(c for c in canon if not _never(first, c, con, explicit_only=True))

    for k, n in sorted(reg.items()):
        if unattributed(k) or k in owner:
            continue
        rec = {"alias_key": k, **n}
        if k.isdigit():
            e = by_phone.get(k[-10:])
            if e:
                out["high"].append({**rec, "person_key": e["person_key"], "display": e["display"],
                                    "person_id": e["person_id"], "rule": "people_db_phone"})
            continue
        cl = claims.get(k, [])
        if len(k.split()) == 1 and len(holders_of(k)) > 1:   # a first name two people carry: never key-wide
            out["ambiguous"].append({**rec, "candidates": holders_of(k), "rule": "first_name_many"})
            continue
        if len(cl) == 1:
            e = cl[0]
            if e["person_key"] != k and not _never(k, e["person_key"], con):
                out["high"].append({**rec, "person_key": e["person_key"], "display": e["display"],
                                    "person_id": e["person_id"], "rule": "people_db_alias"})
            continue
        if len(cl) > 1:
            out["ambiguous"].append({**rec, "candidates": sorted({e["display"] for e in cl}),
                                     "rule": "people_db_many"})
            continue
        words = k.split()
        first = words[0]
        if len(words) == 1:   # a lone first name: the full names that start with it
            holders = {f for f in full_names if f != k and f.split()[0] == first and f not in possessive}
        else:                 # a variant spelling: same surname, first name shares its first 3 letters
            holders = {f for f in full_names if f != k and f.split()[-1] == words[-1]
                       and len(words[-1]) > 2 and not words[-1].isdigit()
                       and f.split()[0][:3] == first[:3]}
        canon = sorted({(claims[h][0]["person_key"] if len(claims.get(h, [])) == 1 else h) for h in holders})
        if len(canon) == 1 and len(words) > 1 and canon[0] not in by_key and (
                reg.get(canon[0], {}).get("rows", 0), k) < (n.get("rows", 0), canon[0]):
            canon = []   # a variant merges toward the people DB name or the better-attested spelling, one way
        if len(canon) == 1 and not _never(k, canon[0], con):
            tgt = canon[0]
            e = by_key.get(tgt) or {"display": _title(tgt), "person_id": None}
            out["medium"].append({**rec, "person_key": tgt, "display": e["display"],
                                  "person_id": e.get("person_id"),
                                  "rule": "first_name_one_holder" if len(words) == 1 else "variant_same_surname"})
        elif len(canon) > 1 and len(words) == 1:
            out["ambiguous"].append({**rec, "candidates": canon, "rule": "first_name_many"})
    # spellings the people DB names for exactly one person that no row uses yet: an alias row now
    # means the first "Dana" that arrives later lands on dana reyes
    for k, cl in sorted(claims.items()):
        if k in reg or len(cl) != 1 or cl[0]["person_key"] == k or k in owner or unattributed(k):
            continue
        if len(k.split()) == 1 and len(holders_of(k)) > 1:
            continue
        e = cl[0]
        out["high"].append({"alias_key": k, "rows": 0, "open": 0, "person_key": e["person_key"],
                            "display": e["display"], "person_id": e["person_id"], "rule": "people_db_alias"})
    # a first-name alias made while one person carried it, now that a second one does: retire it
    out["stale"] = [{"alias_key": a, "person_key": t, "holders": holders_of(a)}
                    for a, t in con.execute("SELECT alias_key, person_key FROM person_alias").fetchall()
                    if len(a.split()) == 1 and len(holders_of(a)) > 1]
    return out


def _title(key: str) -> str:
    return " ".join(w.capitalize() for w in key.split())


def recording_speakers(root: str = RECORDINGS) -> Dict[str, List[str]]:
    """Pocket recording id -> the named speakers in its transcript (the owner excluded, generic labels dropped)."""
    out: Dict[str, List[str]] = {}
    owner = _owner_keys()
    for meta in glob.glob(os.path.join(os.path.expanduser(root), "*", "meta.json")):
        try:
            with open(meta) as f:
                rid = json.load(f).get("recording_id")
            with open(os.path.join(os.path.dirname(meta), "transcript.md"), errors="replace") as f:
                text = f.read()
        except (OSError, ValueError):
            continue
        if not rid:
            continue
        seen: List[str] = []
        lines: Dict[str, int] = {}
        for m in _SPEAKER_LINE.finditer(text):
            name = (m.group(1) or m.group(2) or "").strip()
            if name and not _GENERIC_SPEAKER.match(name) and ledger.raw_key(name) not in owner:
                lines[name] = lines.get(name, 0) + 1
                if name not in seen:
                    seen.append(name)
        total = sum(lines.values())
        top = max(lines, key=lines.get) if lines else None
        _MAIN[rid] = top if top and lines[top] >= 0.6 * total else None
        out[rid] = seen
        _REC_DIRS[rid] = os.path.dirname(meta)
        m = re.search(r"^## Summary\s*\n(.*?)(?:^## |\Z)", text, re.M | re.S)
        _SUMMARIES[rid] = (m.group(1) if m else "")[:4000]
    return out


_SUMMARIES: Dict[str, str] = {}   # recording id -> its summary text (filled by recording_speakers)
_REC_DIRS: Dict[str, str] = {}    # recording id -> its directory
_MAIN: Dict[str, Optional[str]] = {}  # recording id -> the named speaker with >= 60% of the owner-excluded lines


def _mentioned(rid: str, first_index: Dict[str, List[Dict]], limit: int = 5) -> List[str]:
    """People a transcript names by first name (only first names one person carries), most named first."""
    d = _REC_DIRS.get(rid)
    if not d:
        return []
    try:
        with open(os.path.join(d, "transcript.md"), errors="replace") as f:
            text = f.read()
    except OSError:
        return []
    counts: Dict[str, int] = {}
    disp: Dict[str, str] = {}
    for w in re.findall(r"\b[A-Z][a-z]{2,}\b", text):
        cl = first_index.get(w.lower())
        if cl and len(cl) == 1 and ledger.raw_key(w) not in _owner_keys():
            counts[cl[0]["person_key"]] = counts.get(cl[0]["person_key"], 0) + 1
            disp[cl[0]["person_key"]] = cl[0]["display"]
    return [disp[k] for k, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:limit]]


def _carries(full: str, first: str) -> bool:
    """'alexander reyes' carries 'alex'; 'dr dana reyes' carries 'dana'."""
    f = first.split()[0] if first else ""
    return bool(f) and any(w == f or (len(f) >= 3 and w.startswith(f)) for w in full.split())


def _real_name(s: str) -> bool:
    """A sender label that names someone: letters, not the placeholder, not a bare emoji or dot."""
    k = ledger.raw_key(s)
    return bool(re.search(r"[a-z]{2}", k) or (k.isdigit() and len(k) >= 10)) and not unattributed(k)


def _row_context(con: sqlite3.Connection, oid: str, speakers: Dict[str, List[str]],
                 named: Optional[Dict[str, Dict]] = None) -> List[str]:
    """Names this row's own sources point at: a call's named speakers (or, when the transcript has
    only generic speaker labels, the people its summary names), a message's sender."""
    names: List[str] = []
    for e in con.execute("SELECT source, source_ref, sender FROM evidence WHERE obligation_id=?", (oid,)):
        ref = e["source_ref"] or ""
        if ref.startswith("pocket:"):
            rid = ref[7:].split("#", 1)[0]
            got = speakers.get(rid, [])
            if not got and named:
                got = [x["display"] for x in _named_in(_SUMMARIES.get(rid, ""), named)]
            for n in got:
                if n not in names:
                    names.append(n)
        elif (e["source"] or "").startswith("intake:") and e["sender"]:
            s = e["sender"].strip()
            if _real_name(s) and ledger.raw_key(s) not in _owner_keys() and s not in names:
                names.append(s)
    return names


def _name_index(claims, key_map, reg_full) -> Dict[str, Dict]:
    """Spellings that name exactly one person: multi-word names and aliases, register full names."""
    idx: Dict[str, Dict] = {}
    for k, cl in claims.items():
        if len(cl) == 1 and len(k.split()) > 1:
            idx[k] = cl[0]
    for k, p in key_map.items():
        if len(k.split()) > 1:
            idx[k] = {"person_key": p["person_key"], "display": p["display"]}
    for k in reg_full:
        idx.setdefault(k, {"person_key": k, "display": _title(k)})
    return idx


def _named_in(what: str, named: Dict[str, Dict]) -> List[Dict]:
    text = f" {ledger.raw_key(what or '')} "
    out: List[Dict] = []
    for k, e in named.items():
        if f" {k} " in text and all(e["person_key"] != o["person_key"] for o in out):
            out.append(e)
    return out


def row_proposals(con: sqlite3.Connection, people: Iterable[Dict[str, Any]],
                  keys: Dict[str, List[Dict]], speakers: Dict[str, List[str]]) -> Dict[str, List[Dict]]:
    """Per-row resolution for ambiguous first names and unattributed rows, from the row's own context.
    high   = an ambiguous first name and exactly one context person carries it;
    medium = an unattributed row whose source names exactly one counterpart (a 1:1 call or a DM);
    queue  = everything else (the questionnaire)."""
    people = list(people)
    by_key, claims, by_phone = people_index(people)
    key_map = {p["alias_key"]: p for p in keys["high"] + keys["medium"]}
    ambiguous = {p["alias_key"]: p["candidates"] for p in keys["ambiguous"]}
    out: Dict[str, List[Dict]] = {"high": [], "medium": [], "queue": []}
    reg_full = {k for k in _register_keys(con) if len(k.split()) > 1 and not unattributed(k)
                and k not in key_map}
    named = _name_index(claims, key_map, reg_full)
    first_index: Dict[str, List[Dict]] = {}
    for e in list(by_key.values()) + [{"person_key": f, "display": _title(f)} for f in reg_full]:
        fk = e["person_key"].split()[0] if e["person_key"] else ""
        if fk and not fk.isdigit() and all(x["person_key"] != e["person_key"] for x in first_index.get(fk, [])):
            first_index.setdefault(fk, []).append(e)
    marks = ",".join("?" * len(ledger.OPEN_STATUSES))
    for r in con.execute(f"SELECT id, person, person_key, what FROM obligations WHERE status IN ({marks})",
                         ledger.OPEN_STATUSES).fetchall():
        k = r["person_key"]
        if k not in ambiguous and not unattributed(k):
            continue
        ctx = []
        for n in _row_context(con, r["id"], speakers, named):
            ck = ledger.raw_key(n)
            digits = re.sub(r"\D", "", n)
            e = None
            if ck in key_map:
                e = {"person_key": key_map[ck]["person_key"], "display": key_map[ck]["display"]}
            elif len(claims.get(ck, [])) == 1:
                e = claims[ck][0]
            elif len(digits) >= 10 and digits[-10:] in by_phone:
                e = by_phone[digits[-10:]]
            elif len(n.split()) > 1 or ck not in claims:
                e = {"person_key": ck, "display": n}
            if e and e["person_key"] != k and all(e["person_key"] != c["person_key"] for c in ctx):
                ctx.append(e)
        rec = {"obligation_id": r["id"], "old_person": r["person"], "old_key": k}
        if k in ambiguous:
            hits = [c for c in ctx if _carries(c["person_key"], k)
                    and not _never(k, c["person_key"], con, explicit_only=True)]   # an unalias only stops key-wide folds
            if len(hits) == 1:
                out["high"].append({**rec, "new_person": hits[0]["display"], "new_key": hits[0]["person_key"],
                                    "rule": "context_first_name"})
                continue
        elif unattributed(k) and len(hit := _named_in(r["what"], named)) == 1:
            out["high"].append({**rec, "new_person": hit[0]["display"], "new_key": hit[0]["person_key"],
                                "rule": "named_in_task"})
            continue
        elif len(ctx) == 1:
            out["medium"].append({**rec, "new_person": ctx[0]["display"], "new_key": ctx[0]["person_key"],
                                  "rule": "context_sole_counterpart"})
            continue
        cands = [c["display"] for c in ctx if unattributed(k) or _carries(c["person_key"], k)]
        if unattributed(k) and len(cands) > 1:
            mains = {_MAIN.get(ref[7:].split("#", 1)[0]) for (ref,) in con.execute(
                "SELECT source_ref FROM evidence WHERE obligation_id=? AND source_ref LIKE 'pocket:%'",
                (r["id"],)).fetchall()} - {None}
            hit = [c for c in ctx if len(mains) == 1 and ledger.raw_key(c["display"]) == ledger.raw_key(next(iter(mains)))]
            if len(hit) == 1:
                out["medium"].append({**rec, "new_person": hit[0]["display"], "new_key": hit[0]["person_key"],
                                      "rule": "call_main_counterpart"})
                continue
        if unattributed(k) and not cands:
            for (ref,) in con.execute("SELECT source_ref FROM evidence WHERE obligation_id=? AND source_ref LIKE"
                                      " 'pocket:%'", (r["id"],)).fetchall():
                for n in _mentioned(ref[7:].split("#", 1)[0], first_index):
                    if n not in cands:
                        cands.append(n)
            if len(cands) == 1:
                out["medium"].append({**rec, "new_person": cands[0], "new_key": ledger.raw_key(cands[0]),
                                      "rule": "call_sole_named"})
                continue
        for c in ambiguous.get(k, []) + sorted(f for f in reg_full if not unattributed(k) and _carries(f, k)
                                              and f != k):     # the people DB holders of an ambiguous first name
            e = by_key.get(c) or {"display": _title(c)}
            if e["display"] not in cands:
                cands.append(e["display"])
        out["queue"].append({**rec, "candidates": cands[:6]})
    return out


JEV_YES = 0.7
# context rules that place an unattributed row in a counterpart's brief without claiming it is theirs
PLACEMENT_RULES = ("context_sole_counterpart", "call_sole_named", "call_main_counterpart", "jev_pick")
EXCERPT_CAP = 1500


def _jev_state(con: sqlite3.Connection, oid: str) -> Dict[str, Any]:
    row = con.execute("SELECT what, direction FROM obligations WHERE id=?", (oid,)).fetchone()
    lines, total = [], 0
    for e in con.execute("SELECT sender, label, excerpt FROM evidence WHERE obligation_id=? ORDER BY ts DESC",
                         (oid,)).fetchall():
        line = f"[{e['label'] or ''}] {e['sender'] or ''}: {(e['excerpt'] or '').strip()}"
        if total + len(line) > EXCERPT_CAP and lines:
            break
        lines.append(line[:EXCERPT_CAP])
        total += len(line)
    return {"task": row["what"], "direction": row["direction"], "evidence": "\n".join(reversed(lines))}


def jev_pass(proposal: Dict[str, Any], decide, path: Optional[str] = None) -> Dict[str, int]:
    """Queue rows with candidates: Jev picks the counterpart from them (or none). A confident pick
    moves the row to proposal['rows']['jev']; the rest stay queued. Jev reads the excerpt in-process;
    only its choice is kept."""
    con = sqlite3.connect(f"file:{path or ledger.db_path()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    moved, kept, errors = [], [], 0
    try:
        for q in proposal["rows"]["queue"]:
            cands = q.get("candidates") or []
            if not cands:
                kept.append(q)
                continue
            crit = {f"c{i}": f"{c}" for i, c in enumerate(cands)}
            crit["none"] = "someone else, or cannot tell from the evidence"
            qs = {"who": {"type": "choice", "criteria": crit, "instructions": (
                "`task` is an obligation of the owner: something they promised, was asked, or is owed. "
                "Which person is it WITH: the one they promised it to, who asked them, or who owes it? Pick a "
                "named option only when the evidence makes it clear.")}}
            try:
                a = decide(_jev_state(con, q["obligation_id"]), qs)["answers"]["who"]
            except Exception:
                errors += 1
                kept.append(q)
                continue
            ch = a.get("choice")
            if ch in crit and ch != "none" and a.get("confidence", 0) >= JEV_YES:
                name = cands[int(ch[1:])]
                moved.append({k: v for k, v in q.items() if k != "candidates"}
                             | {"new_person": name, "new_key": ledger.person_key(name, path), "rule": "jev_pick",
                                "confidence": round(a.get("confidence", 0), 2)})
            else:
                kept.append(q)
    finally:
        con.close()
    proposal["rows"]["jev"] = moved
    proposal["rows"]["queue"] = kept
    return {"picked": len(moved), "queued": len(kept), "errors": errors}


def live_decide(state, questions):
    import sys
    sys.path.insert(0, os.path.expanduser("~/orchestra-overlay/scripts"))
    from jev.client import default_decide
    return default_decide(state, questions)


def propose(path: Optional[str] = None, people: Optional[List[Dict[str, Any]]] = None,
            speakers: Optional[Dict[str, List[str]]] = None) -> Dict[str, Any]:
    _owner_keys()   # fail closed before reading anything: no owner names, no proposal
    if people is None:
        from . import stakes
        people = stakes._people_live()
    con = sqlite3.connect(f"file:{path or ledger.db_path()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        try:
            con.execute("SELECT 1 FROM person_alias LIMIT 1")
        except sqlite3.OperationalError:   # a register the spine has not touched yet
            con.close()
            con = ledger.connect(path)
            ensure(con)
        keys = key_proposals(con, people)
        rows = row_proposals(con, people, keys, recording_speakers() if speakers is None else speakers)
    finally:
        con.close()
    return {"keys": keys, "rows": rows, "stale": keys.pop("stale", [])}


# --------------------------------------------------------------------------- apply (on gm's OK)

def backup(path: Optional[str] = None) -> str:
    """A 0600 snapshot of the register under a name no other backup can take (two applies in one second
    each keep their own before-image)."""
    src = path or ledger.db_path()
    stem = f"{os.path.splitext(src)[0]}.before-persons-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    for n in range(1000):
        dst = f"{stem}.db" if n == 0 else f"{stem}-{n}.db"
        try:
            os.close(os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            break
        except FileExistsError:
            continue
    else:
        raise RuntimeError(f"no free backup name for {stem}")
    s = sqlite3.connect(src)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    os.chmod(dst, 0o600)
    return dst


def _root(con, key: str) -> Optional[str]:
    """Follow person_alias from `key` to its root. None when the walk meets a cycle."""
    seen = {key}
    while True:
        r = con.execute("SELECT person_key FROM person_alias WHERE alias_key=?", (key,)).fetchone()
        if not r:
            return key
        key = r[0]
        if key in seen:
            return None
        seen.add(key)


def _below(con, key: str) -> set:
    """`key` and every spelling that resolves through it."""
    out, todo = {key}, [key]
    while todo:
        for (a,) in con.execute("SELECT alias_key FROM person_alias WHERE person_key=?", (todo.pop(),)).fetchall():
            if a not in out:
                out.add(a)
                todo.append(a)
    return out


def _root_display(con, root: str, fallback: str) -> str:
    r = con.execute("SELECT display_name FROM person_alias WHERE person_key=? ORDER BY at LIMIT 1", (root,)).fetchone()
    return r[0] if r else fallback


def _add_alias(con, alias: str, target: str, display: str, person_id, rule: str, now: int) -> Optional[str]:
    """Store the edge alias -> target (kept as given, so unalias can take one link out) and return the
    root it resolves to. Refused (None) when it would close a cycle, or when ANY spelling under the alias
    is never-merge with ANY spelling of the target's person (no bypass through a chain)."""
    root = _root(con, target)
    below = _below(con, alias)
    if root is None or root in below:
        return None
    have = con.execute("SELECT person_key FROM person_alias WHERE alias_key=?", (alias,)).fetchone()
    if have and have[0] != target:   # re-targeting would strand the rows it already moved: unalias first
        return None
    group = _below(con, root)
    if any(_never(u, v, con) for u in below for v in group):
        return None
    con.execute("INSERT OR REPLACE INTO person_alias (alias_key, person_key, display_name, person_id, rule, at)"
                " VALUES (?,?,?,?,?,?)", (alias, target, display, person_id, rule, now))
    return root


def apply(proposal: Dict[str, Any], levels: Iterable[str] = ("high",), path: Optional[str] = None,
          now: Optional[int] = None, take_backup: bool = True) -> Dict[str, Any]:
    """Write the chosen levels: alias rows, then every affected obligation rewritten to the canonical
    name + key (old values kept in person_resolution), unresolved rows into unattributed_queue.
    One IMMEDIATE transaction: nothing another writer commits can slip between a read and its write."""
    levels = set(levels)
    now = int(now if now is not None else time.time())
    bak = backup(path) if take_backup else None
    from . import stakes
    con = stakes.connect(path)          # the register + its side tables (relationship_cache)
    ensure(con)
    moved = aliases = retired = 0
    try:
        with con:
            con.execute("BEGIN IMMEDIATE")
            for lv in ("high", "medium", "jev"):
                if lv not in levels:
                    continue
                for p in proposal["keys"].get(lv, []) if lv != "jev" else []:
                    same = con.execute("SELECT 1 FROM person_alias WHERE alias_key=? AND person_key=?",
                                       (p["alias_key"], p["person_key"])).fetchone()
                    root = _root(con, p["person_key"]) if same else _add_alias(con, p["alias_key"], p["person_key"], p["display"], p.get("person_id"),
                                      f"{p['rule']}:{lv}", now)
                    if root is None:
                        continue
                    aliases += 0 if same else 1
                    for a in sorted(_below(con, p["alias_key"])):   # the alias and every spelling under it
                        t = _safe_root(con, a)
                        if t != a:
                            moved += _rewrite(con, a, None, _root_display(con, t, p["display"] if t == root else _title(t)),
                                              t, f"key:{p['rule']}", now)
                for p in proposal["rows"].get(lv, []):
                    if _never(p["old_key"], p["new_key"], con, explicit_only=True):
                        continue
                    name = p["new_person"]
                    place = unattributed(p["old_key"]) and p["rule"] in PLACEMENT_RULES
                    if place:
                        # brief placement, not identity (gm msg_d79d709e): the row joins the counterpart's
                        # brief as "someone Dana mentioned", never as a promise to Dana herself
                        name = f"someone {name.split()[0]} mentioned"
                    n = _rewrite(con, p["old_key"], p["obligation_id"], name, p["new_key"], f"row:{p['rule']}", now)
                    if n and place:   # only a row that actually moved gets a placement (a stale proposal writes nothing)
                        con.execute("INSERT OR REPLACE INTO person_placement (obligation_id, via_key, third_party,"
                                    " rule, at) VALUES (?,?,?,?,?)", (p["obligation_id"], p["new_key"], 1, p["rule"], now))
                    moved += n
            if "stale" in levels:   # never part of a routine apply: gm confirms the list first
                for st in proposal.get("stale", []):
                    if con.execute("SELECT 1 FROM person_alias WHERE alias_key=? AND person_key=?",   # still as proposed
                                   (st["alias_key"], st["person_key"])).fetchone():
                        moved += _unalias(con, st["alias_key"], record_never=False, now=now)
                        retired += 1
            for p in proposal["rows"].get("queue", []):   # only a row still where the proposal saw it
                con.execute("INSERT OR REPLACE INTO unattributed_queue (obligation_id, candidates, tried, at)"
                            " SELECT ?,?,?,? WHERE EXISTS (SELECT 1 FROM obligations WHERE id=? AND person_key=?)",
                            (p["obligation_id"], json.dumps(p.get("candidates") or []), "context", now,
                             p["obligation_id"], p["old_key"]))
            # relationship_cache follows the person: the canonical key inherits a non-"other" answer
            for (a, c) in con.execute("SELECT alias_key, person_key FROM person_alias").fetchall():
                c = _root(con, a) or c
                hit = con.execute("SELECT relationship, source, at FROM relationship_cache WHERE person_key=?",
                                  (a,)).fetchone()
                if hit and hit[0] != "other":
                    con.execute("INSERT OR IGNORE INTO relationship_cache (person_key, relationship, source, at)"
                                " VALUES (?,?,?,?)", (c, hit[0], hit[1], hit[2]))
    finally:
        con.close()
    reset_cache()
    return {"backup": bak, "aliases": aliases, "rows_moved": moved, "aliases_retired": retired}


def reapply_aliases(path: Optional[str] = None, now: Optional[int] = None) -> int:
    """Rows written under a spelling that is now an alias (by code that predates the spine, or between
    the merge and this code going live) move to the canonical person. Idempotent; run every sweep.
    Pinned rows (undone by hand), never-merge pairs and aliases caught in a cycle are left alone."""
    now = int(now if now is not None else time.time())
    con = ledger.connect(path)
    ensure(con)
    n = 0
    try:
        with con:
            con.execute("BEGIN IMMEDIATE")
            for a in con.execute("SELECT alias_key, person_key, display_name, rule FROM person_alias").fetchall():
                t = _safe_root(con, a["alias_key"])
                if t == a["alias_key"]:
                    continue
                n += _rewrite(con, a["alias_key"], None, _root_display(con, t, a["display_name"]), t,
                              f"realias:{a['rule']}", now)
    finally:
        con.close()
    if n:
        reset_cache()
    return n


def _safe_target(raw: Dict[str, str], never: set, k: str) -> str:
    """Where `k` resolves without crossing a never-merge pair: follow its links up while no link splits a
    pair (some spelling at or under the link's lower end never-merge with one elsewhere in the group);
    stop below the first link that does. `k` itself on a cycle or when its own link crosses. The one
    rule for new sightings (alias_map) and for every writer (apply, sweeps, unalias)."""
    path, seen = [k], {k}
    while path[-1] in raw and raw[path[-1]] not in seen:
        path.append(raw[path[-1]])
        seen.add(path[-1])
    if path[-1] in raw:              # a cycle
        return k
    if not never:
        return path[-1]
    down: Dict[str, set] = {}
    for a, t in raw.items():
        down.setdefault(t, set()).add(a)

    def under(x: str) -> set:
        out, todo = {x}, [x]
        while todo:
            for a in down.get(todo.pop(), ()):
                if a not in out:
                    out.add(a)
                    todo.append(a)
        return out
    group = under(path[-1])
    for node in path[:-1]:
        sub = under(node)
        rest = group - sub
        if any(frozenset({u, v}) in never for u in sub for v in rest):
            return node
    return path[-1]


def _safe_root(con, k: str) -> str:
    raw = dict(con.execute("SELECT alias_key, person_key FROM person_alias").fetchall())
    never = {frozenset(r) for r in con.execute("SELECT a_key, b_key FROM person_never_merge")}
    return _safe_target(raw, never, k)


def _rewrite(con, old_key: str, oid: Optional[str], new_person: str, new_key: str, rule: str, now: int) -> int:
    """Move the rows under `old_key` (or the one row `oid`, only while it is still under `old_key`) to
    new_person/new_key. Pinned rows stay. A placed row keeps its "someone X mentioned" label. Each move
    logs what it replaced (name, key, placement, queue entry) so undo restores all of it. updated_at is
    not touched: the person was renamed, the work did not change (old done rows must not look fresh)."""
    sql = "SELECT o.id, o.person, o.person_key FROM obligations o WHERE o.person_key=?"
    args: tuple = (old_key,)
    if oid is not None:   # an explicit row move (a correction, a questionnaire answer) outranks a pin
        sql += " AND o.id=?"
        args = (old_key, oid)
    else:                 # a key-level sweep leaves rows undone by hand where they were put back
        sql += " AND NOT EXISTS (SELECT 1 FROM person_pin p WHERE p.obligation_id=o.id AND p.person_key=o.person_key)"
    n = 0
    for r in con.execute(sql, args).fetchall():
        placed = con.execute("SELECT via_key, third_party, rule, at FROM person_placement WHERE obligation_id=?",
                             (r["id"],)).fetchone()
        queued = con.execute("SELECT candidates, tried, at FROM unattributed_queue WHERE obligation_id=?",
                             (r["id"],)).fetchone()
        person = r["person"] if (placed and placed[1] and (r["person"] or "").startswith("someone ")
                                 and oid is None) else new_person
        if r["person_key"] == new_key and r["person"] == person:
            continue
        prior = json.dumps({"placement": list(placed) if placed else None, "queue": list(queued) if queued else None})
        cur = con.execute("UPDATE obligations SET person=?, person_key=? WHERE id=? AND person_key=?",
                          (person, new_key, r["id"], r["person_key"]))
        if not cur.rowcount:
            continue
        if placed and oid is None:     # a key merge: the placement follows the person
            con.execute("UPDATE person_placement SET via_key=? WHERE obligation_id=?", (new_key, r["id"]))
        elif placed:                   # a row correction: the old placement no longer holds (prior keeps it)
            con.execute("DELETE FROM person_placement WHERE obligation_id=?", (r["id"],))
        con.execute("INSERT INTO person_resolution (obligation_id, old_person, old_key, new_person, new_key,"
                    " rule, at, prior) VALUES (?,?,?,?,?,?,?,?)",
                    (r["id"], r["person"], r["person_key"], person, new_key, rule, now, prior))
        con.execute("DELETE FROM unattributed_queue WHERE obligation_id=?", (r["id"],))
        if oid is not None:
            con.execute("DELETE FROM person_pin WHERE obligation_id=?", (r["id"],))
        n += 1
    return n


def _restore(con, oid: str, res) -> bool:
    """Put one row back to its state before resolution `res`, only if it still sits where `res` left it."""
    cur = con.execute("UPDATE obligations SET person=?, person_key=? WHERE id=? AND person_key=?",
                      (res["old_person"], res["old_key"], oid, res["new_key"]))
    if not cur.rowcount:
        return False
    prior = json.loads(res["prior"]) if res["prior"] else {}
    con.execute("DELETE FROM person_placement WHERE obligation_id=?", (oid,))
    if prior.get("placement"):
        con.execute("INSERT INTO person_placement (obligation_id, via_key, third_party, rule, at) VALUES (?,?,?,?,?)",
                    (oid, *prior["placement"]))
    con.execute("DELETE FROM unattributed_queue WHERE obligation_id=?", (oid,))
    if prior.get("queue"):
        con.execute("INSERT INTO unattributed_queue (obligation_id, candidates, tried, at) VALUES (?,?,?,?)",
                    (oid, *prior["queue"]))
    con.execute("DELETE FROM person_resolution WHERE id=?", (res["id"],))
    return True


def undo(obligation_id: str, path: Optional[str] = None) -> bool:
    """Put one row back to the name it had before its latest rewrite, and pin it there so the next sweep
    does not merge it again. Refused (False) when the row has moved since that rewrite."""
    con = ledger.connect(path)
    ensure(con)
    try:
        with con:
            con.execute("BEGIN IMMEDIATE")
            r = con.execute("SELECT id, old_person, old_key, new_key, prior FROM person_resolution"
                            " WHERE obligation_id=? ORDER BY id DESC LIMIT 1", (obligation_id,)).fetchone()
            if not r or not _restore(con, obligation_id, r):
                return False
            con.execute("INSERT OR REPLACE INTO person_pin (obligation_id, person_key, at) VALUES (?,?,?)",
                        (obligation_id, r["old_key"], int(time.time())))
        return True
    finally:
        con.close()


_KEY_RULES = ("key:", "realias:")


def _unalias(con, key: str, record_never: bool = True, now: Optional[int] = None) -> int:
    """Inside the caller's transaction: take the link `key -> ...` out and move back every row on the old
    root that came from a spelling under it, however it got there (a key-level move logged against any
    spelling below the link, a sweep, or a sighting recorded straight onto the root while the alias was
    live). A row's path back must be all key-level; a row corrected by hand on the way stays put.
    Rows then follow the links that remain (Dee -> Dana survives taking out Dana -> Dana Reyes)."""
    now = int(now if now is not None else time.time())
    had = con.execute("SELECT person_key FROM person_alias WHERE alias_key=?", (key,)).fetchone()
    if not had:
        return 0
    below, old_root = _below(con, key), _root(con, key)
    if record_never:   # the next propose must not merge them again
        con.execute("INSERT OR IGNORE INTO person_never_merge (a_key, b_key, at, source) VALUES (?,?,?,'unalias')",
                    (key, old_root or had[0], now))
    con.execute("DELETE FROM person_alias WHERE alias_key=?", (key,))
    n = 0
    for row in con.execute("SELECT o.id, o.person, o.person_key FROM obligations o WHERE o.person_key=? AND NOT EXISTS"
                           " (SELECT 1 FROM person_pin p WHERE p.obligation_id=o.id AND p.person_key=o.person_key)",
                           (old_root,)).fetchall():
        tail, cur = [], old_root
        for res in con.execute("SELECT id, old_person, old_key, new_key, prior, rule FROM person_resolution"
                               " WHERE obligation_id=? ORDER BY id DESC", (row["id"],)).fetchall():
            if res["new_key"] != cur or not res["rule"].startswith(_KEY_RULES):
                break
            tail.append(res)
            cur = res["old_key"]
        spelling = tail[-1]["old_key"] if tail else ledger.raw_key(row["person"])
        if spelling not in below:
            continue
        if tail:
            if all(_restore(con, row["id"], res) for res in tail):
                n += 1
        else:
            placed = con.execute("SELECT via_key, third_party, rule, at FROM person_placement WHERE obligation_id=?",
                                 (row["id"],)).fetchone()
            queued = con.execute("SELECT candidates, tried, at FROM unattributed_queue WHERE obligation_id=?",
                                 (row["id"],)).fetchone()
            cur = con.execute("UPDATE obligations SET person_key=? WHERE id=? AND person_key=?",
                              (spelling, row["id"], old_root))
            if cur.rowcount:
                con.execute("INSERT INTO person_resolution (obligation_id, old_person, old_key, new_person, new_key,"
                            " rule, at, prior) VALUES (?,?,?,?,?,?,?,?)",
                            (row["id"], row["person"], old_root, row["person"], spelling, "unalias", now,
                             json.dumps({"placement": list(placed) if placed else None,
                                         "queue": list(queued) if queued else None})))
                n += 1
    for sp in sorted(below):   # along the links that remain
        t = _safe_root(con, sp)
        if t != sp:
            _rewrite(con, sp, None, _root_display(con, t, _title(t)), t, "realias:unalias", now)
    return n


def unalias(name: str, path: Optional[str] = None) -> int:
    """Take one alias link out (see _unalias) and record never-merge so the next propose does not redo
    it. Returns rows moved back off the old root."""
    con = ledger.connect(path)
    ensure(con)
    try:
        with con:
            con.execute("BEGIN IMMEDIATE")
            n = _unalias(con, ledger.raw_key(name))
    finally:
        con.close()
    reset_cache()
    return n


# --------------------------------------------------------------------------- relationship backfill

REL_YES = 0.7


def relationship_proposals(decide, path: Optional[str] = None,
                           people: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Per person whose live rows say relationship 'other': the people DB tier, else what the same
    person's other rows already say, else ONE Jev question over that person's rows. Read-only."""
    from . import stakes
    people = stakes._people_live() if people is None else people
    by_key, claims, _ = people_index(people)
    con = sqlite3.connect(f"file:{path or ledger.db_path()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    out: List[Dict[str, Any]] = []
    try:
        marks = ",".join("?" * len(ledger.OPEN_STATUSES))
        rows = con.execute(f"SELECT o.id, o.person, o.person_key, o.what, o.kind, s.relationship FROM obligations o"
                           f" JOIN stakes s ON s.obligation_id=o.id WHERE o.status IN ({marks})",
                           ledger.OPEN_STATUSES).fetchall()
        per: Dict[str, List] = {}
        for r in rows:
            per.setdefault(r["person_key"], []).append(r)
        for key, rs in per.items():
            others = [r for r in rs if (r["relationship"] or "other") == "other"]
            if not others or unattributed(key):
                continue
            rec = {"person_key": key, "person": rs[0]["person"], "rows": [r["id"] for r in others]}
            cl = claims.get(key, [])
            t = stakes.tier(cl[0]["relationship"]) if len(cl) == 1 else None
            if t:
                out.append({**rec, "relationship": t, "source": "people_db", "confidence": 1.0})
                continue
            known = [r["relationship"] for r in rs if r["relationship"] and r["relationship"] != "other"]
            if known and len(set(known)) == 1:
                out.append({**rec, "relationship": known[0], "source": "same_person", "confidence": 0.9})
                continue
            ev = []
            for r in rs[:6]:
                for e in con.execute("SELECT sender, label, excerpt FROM evidence WHERE obligation_id=? LIMIT 2",
                                     (r["id"],)):
                    ev.append(f"[{e['label'] or ''}] {(e['excerpt'] or '')[:250]}")
            state = {"person": rs[0]["person"], "tasks": "; ".join(r["what"] for r in rs[:8]),
                     "evidence": "\n".join(ev)[:1500]}
            try:
                a = decide(state, stakes_rel_question())["answers"]["relationship"]
            except Exception:
                continue
            out.append({**rec, "relationship": a.get("choice") or "other", "source": "jev",
                        "confidence": round(float(a.get("confidence") or 0), 2)})
    finally:
        con.close()
    return out


def stakes_rel_question() -> Dict[str, Any]:
    from . import stakes_extract
    return stakes_extract.REL_QUESTION


def apply_relationships(props: List[Dict[str, Any]], path: Optional[str] = None, now: Optional[int] = None,
                        min_conf: float = REL_YES) -> Dict[str, int]:
    """Write the confident ones (people DB / same person / Jev >= min_conf) to stakes + relationship_cache."""
    from . import stakes
    now = int(now if now is not None else time.time())
    con = stakes.connect(path)
    n = held = 0
    try:
        with con:
            for p in props:
                if p["relationship"] not in stakes.RELATIONSHIPS or p["relationship"] == "other" \
                        or p["confidence"] < min_conf:
                    held += 1
                    continue
                marks = ",".join("?" * len(p["rows"]))
                con.execute(f"UPDATE stakes SET relationship=?, relationship_source=?, updated_at=? WHERE"
                            f" obligation_id IN ({marks}) AND COALESCE(relationship,'other')='other'",
                            (p["relationship"], f"backfill:{p['source']}", now, *p["rows"]))
                con.execute("INSERT OR REPLACE INTO relationship_cache (person_key, relationship, source, at)"
                            " VALUES (?,?,?,?)", (p["person_key"], p["relationship"], f"backfill:{p['source']}", now))
                n += 1
    finally:
        con.close()
    return {"applied_people": n, "held_people": held}


# --------------------------------------------------------------------------- lookup for ledger.person_key

_CACHE: Dict[str, Any] = {"path": None, "stamp": None, "map": {}}


def reset_cache() -> None:
    _CACHE.update(path=None, stamp=None, map={})


def _stamp(path: str):
    out = []
    for p in (path, path + "-wal"):
        try:
            st = os.stat(p)
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def alias_map(path: Optional[str] = None) -> Dict[str, str]:  # noqa: C901
    """alias_key -> person_key from the register, re-read when the file changes. Empty when the
    register or the table does not exist (a fresh test database)."""
    path = path or ledger.db_path()
    stamp = _stamp(path)
    if _CACHE["path"] == path and _CACHE["stamp"] == stamp:
        return _CACHE["map"]
    m: Dict[str, str] = {}
    if stamp[0] is not None:
        last = _CACHE["map"] if _CACHE["path"] == path else {}
        never: set = set()
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            try:
                raw = dict(con.execute("SELECT alias_key, person_key FROM person_alias").fetchall())
                never = {frozenset(r) for r in con.execute("SELECT a_key, b_key FROM person_never_merge")}
            finally:
                con.close()
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):
                return last        # locked / can't open: the last good map, cache nothing new
            raw = {} if "person_alias" in str(e) else raw
        except sqlite3.Error:
            return last
        for k in raw:              # to the root, or the deepest ancestor that crosses no never-merge pair
            t = _safe_target(raw, never, k)
            if t != k:
                m[k] = t
    _CACHE.update(path=path, stamp=stamp, map=m)
    return m


# --------------------------------------------------------------------------- CLI

def _counts(path: Optional[str] = None) -> Dict[str, Any]:
    con = sqlite3.connect(f"file:{path or ledger.db_path()}?mode=ro", uri=True)
    try:
        marks = ",".join("?" * len(ledger.OPEN_STATUSES))
        q = lambda s, a=(): con.execute(s, a).fetchone()[0]
        unk = [ledger.raw_key(ledger.UNKNOWN_PERSON)]
        return {
            "distinct_person_key": q("SELECT count(DISTINCT person_key) FROM obligations"),
            "distinct_open": q(f"SELECT count(DISTINCT person_key) FROM obligations WHERE status IN ({marks})",
                               ledger.OPEN_STATUSES),
            "unattributed_open": q(f"SELECT count(*) FROM obligations WHERE status IN ({marks}) AND"
                                   " (person_key=? OR person_key='someone' OR person_key LIKE 'someone %')",
                                   (*ledger.OPEN_STATUSES, *unk)),
        }
    finally:
        con.close()


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("propose")
    p.add_argument("--out", required=True, help="proposal JSON (0600; names only, no excerpts)")
    a = sub.add_parser("apply")
    a.add_argument("--in", dest="inp", required=True)
    a.add_argument("--levels", default="high")
    sub.add_parser("counts")
    nm = sub.add_parser("never-merge")
    nm.add_argument("a")
    nm.add_argument("b")
    u = sub.add_parser("undo")
    u.add_argument("obligation_id")
    ua = sub.add_parser("unalias")
    ua.add_argument("name")
    args = ap.parse_args(argv)
    if args.cmd == "propose":
        prop = propose()
        fd = os.open(args.out, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)   # an older file with looser permissions gets tightened too
        with os.fdopen(fd, "w") as f:
            json.dump(prop, f, indent=1)
        print(json.dumps({k: ({lv: len(v) for lv, v in prop[k].items()} if isinstance(prop[k], dict) else len(prop[k]))
                          for k in prop}))
    elif args.cmd == "apply":
        with open(args.inp) as f:
            prop = json.load(f)
        print(json.dumps(apply(prop, args.levels.split(","))))
        print(json.dumps(_counts()))
    elif args.cmd == "counts":
        print(json.dumps(_counts()))
    elif args.cmd == "never-merge":
        try:
            print(json.dumps({"links_cut": never_merge(args.a, args.b)}))
        except ValueError as e:
            print(e)
            return 2
    elif args.cmd == "undo":
        print(undo(args.obligation_id))
    elif args.cmd == "unalias":
        print(json.dumps({"rows_moved_back": unalias(args.name)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
