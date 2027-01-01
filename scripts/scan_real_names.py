#!/usr/bin/env python3
"""Refuse a push whose ADDED lines or commit messages carry a real person's name.

The repo is public; the people an install knows about are not. Fixtures, docstrings and commit
messages picked up real contacts' names one paste at a time, and no CI job can see that class:
CI has no list of who is real. This machine does, so the check runs here, in the pre-push hook.

WHERE THE NAMES COME FROM. Only local, private sources, read at run time. The repo never carries a
name list (that would publish the very names the scan protects):
  - the accountability register (ACCOUNTABILITY_DB, default ~/.orchestra/state/accountability/obligations.db):
    people, person keys, aliases;
  - the message-intake contacts (ARTURO_MESSAGES_STORE, default <ORCHESTRA_DIR>/state/message-intake/intake-store.db);
  - the local API's people list (ARTURO_PEOPLE_URL, default http://127.0.0.1:<ORCHESTRA_API_PORT or 8888>/api/people).
NAME_SCAN_REGISTER_DB / NAME_SCAN_CONTACTS_DB / NAME_SCAN_PEOPLE_URL override each one ("off" turns one off).
NAME_SCAN_NAMES_FILE (one name per line) replaces all three: tests use it with fictional names.
When no source is readable (a public clone has none) the scan says so on stderr and passes.

WHAT MATCHES. Each full name and alias; a surname alone at 5+ letters; a first name alone at 4+
letters. Case-insensitive, on word boundaries ("first.last@", "person:first-last" and "first_last"
all match; a name inside a longer word does not). Accents are folded first.

WHAT DOES NOT BLOCK.
  - The owner's own names. They are already public in this repo; they are read from local config,
    never from the repo: ORCHESTRA_OWNER_NAMES / OWNER_NAMES / POSTCALL_SHAW_NAMES (comma lists),
    <ORCHESTRA_DIR>/config/owner-names (one per line) and `git config --get-all orchestra.ownerName`.
  - scripts/real_names.allow: common words that happen to be someone's name. NON-PERSON tokens only
    (it is public). A person-shaped false positive goes in the LOCAL allow file instead:
    <ORCHESTRA_DIR>/config/name-scan.allow (or NAME_SCAN_LOCAL_ALLOW).
  - scripts/real_names_baseline.txt: accepted pre-existing hits, one sha256(path + "\\0" + token)
    per line. It never stores a name. A baselined token in that file passes; the same token in a
    new file, or a new token anywhere, blocks.

Usage:
  scan_real_names.py --pre-push            refs on stdin, as git hands them to a pre-push hook
  scan_real_names.py --range BASE HEAD     one range (added lines + commit messages)
  scan_real_names.py --all-files [--write-baseline]   every tracked file, whole content
Exit 1 lists each hit as path:line and the matched token (on stderr, never in a file).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import unicodedata
import urllib.request
from typing import Dict, Iterable, List, Optional, Set, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ALLOW_FILE = os.path.join(HERE, "real_names.allow")
BASELINE_FILE = os.path.join(HERE, "real_names_baseline.txt")
ZERO = "0" * 40
PLACEHOLDER = re.compile(r"^(someone|unknown|speaker|you|me|owner|operator)\b")
MAX_WORDS = 4


def _orch_dir() -> str:
    return os.environ.get("ORCHESTRA_DIR") or os.path.expanduser("~/.orchestra")


def norm(s: str) -> str:
    """Lowercase, accents folded, every run of non-alphanumerics one space."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


# --------------------------------------------------------------------------- sources

def _src(env: str, fallback: str) -> str:
    v = os.environ.get(env)
    return fallback if v is None else v


def _ro(db: str) -> Optional[sqlite3.Connection]:
    if not db or db == "off" or not os.path.isfile(os.path.expanduser(db)):
        return None
    try:
        con = sqlite3.connect(f"file:{os.path.expanduser(db)}?mode=ro", uri=True, timeout=5)
        con.execute("PRAGMA query_only=1")
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return con
    except sqlite3.Error:
        return None


def _column(con: sqlite3.Connection, q: str) -> List:
    try:
        return con.execute(q).fetchall()
    except sqlite3.Error:
        return []


def _json_list(v) -> List[str]:
    try:
        x = json.loads(v or "[]")
    except (ValueError, TypeError):
        return []
    return [s for s in x if isinstance(s, str)] if isinstance(x, list) else []


def live_names() -> Tuple[Set[str], List[str]]:
    """(names, sources read). Every source is optional; none readable -> (set(), [])."""
    names: Set[str] = set()
    used: List[str] = []
    reg = _src("NAME_SCAN_REGISTER_DB", os.environ.get("ACCOUNTABILITY_DB")
               or "~/.orchestra/state/accountability/obligations.db")
    con = _ro(reg)
    if con is not None:
        used.append("register")
        for q in ("SELECT DISTINCT person FROM obligations", "SELECT DISTINCT person_key FROM obligations",
                  "SELECT alias_key FROM person_alias", "SELECT person_key FROM person_alias",
                  "SELECT display_name FROM person_alias"):
            names |= {r[0] for r in _column(con, q) if isinstance(r[0], str)}
        con.close()
    contacts = _src("NAME_SCAN_CONTACTS_DB", os.environ.get("ARTURO_MESSAGES_STORE")
                    or os.path.join(_orch_dir(), "state", "message-intake", "intake-store.db"))
    con = _ro(contacts)
    if con is not None:
        used.append("contacts")
        for name, aliases in _column(con, "SELECT name, aliases FROM contacts"):
            if isinstance(name, str):
                names.add(name)
            names |= set(_json_list(aliases))
        con.close()
    port = os.environ.get("ORCHESTRA_API_PORT") or "8888"
    url = _src("NAME_SCAN_PEOPLE_URL", os.environ.get("ARTURO_PEOPLE_URL") or f"http://127.0.0.1:{port}/api/people")
    if url and url != "off":
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                d = json.load(r)
            people = d.get("people", []) if isinstance(d, dict) else d
            got = 0
            for p in people if isinstance(people, list) else []:
                if isinstance(p, dict):
                    if isinstance(p.get("name"), str):
                        names.add(p["name"])
                        got += 1
                    names |= {a for a in (p.get("aliases") or []) if isinstance(a, str)}
            if got:
                used.append("people")
        except Exception:
            pass
    return {n for n in names if n and n.strip()}, used


def owner_names() -> Set[str]:
    out: Set[str] = set()
    for env in ("ORCHESTRA_OWNER_NAMES", "OWNER_NAMES", "POSTCALL_SHAW_NAMES"):
        out |= {n for n in (os.environ.get(env) or "").split(",") if n.strip()}
    out |= set(_lines(os.path.join(_orch_dir(), "config", "owner-names")))
    try:
        r = subprocess.run(["git", "config", "--get-all", "orchestra.ownerName"], capture_output=True, text=True)
        out |= {l for l in r.stdout.splitlines() if l.strip()}
    except OSError:
        pass
    return out


def _lines(path: str) -> List[str]:
    try:
        with open(path, encoding="utf-8") as f:
            return [l.strip() for l in f if l.strip() and not l.lstrip().startswith("#")]
    except OSError:
        return []


# --------------------------------------------------------------------------- patterns

def tokens_of(name: str) -> Set[str]:
    """The tokens one name leaks as: the full name, a 5+ letter surname, a 4+ letter first name."""
    k = norm(name)
    if not k or PLACEHOLDER.match(k) or k.replace(" ", "").isdigit():
        return set()
    words = k.split()
    out: Set[str] = set()
    if len(words) >= 2 and all(len(w) >= 2 for w in words[:2]):
        out.add(" ".join(words[:MAX_WORDS]))
    if len(words) >= 2 and len(words[-1]) >= 5 and words[-1].isalpha():
        out.add(words[-1])
    if len(words[0]) >= 4 and words[0].isalpha():
        out.add(words[0])
    return out


def patterns(names: Iterable[str], owners: Iterable[str], allow: Iterable[str]) -> Set[str]:
    pats: Set[str] = set()
    for n in names:
        pats |= tokens_of(n)
    ok = {norm(a) for a in allow if norm(a)}
    for o in owners:
        ok |= tokens_of(o) | set(norm(o).split()) | ({norm(o)} if norm(o) else set())
    return {p for p in pats if p not in ok}


def line_hits(text: str, pats: Set[str]) -> List[str]:
    words = norm(text).split()
    found = set()
    for i in range(len(words)):
        for n in range(1, MAX_WORDS + 1):
            if i + n > len(words):
                break
            t = " ".join(words[i:i + n])
            if t in pats:
                found.add(t)
    return sorted(found)


def baseline_key(path: str, token: str) -> str:
    return hashlib.sha256((path + "\0" + token).encode("utf-8")).hexdigest()


def load_baseline(path: str) -> Set[str]:
    return {l.split()[0] for l in _lines(path) if re.fullmatch(r"[0-9a-f]{64}", l.split()[0])}


# --------------------------------------------------------------------------- git

def git(*args: str) -> str:
    return subprocess.run(["git", "-c", "core.quotePath=false", *args], capture_output=True, text=True,
                          check=True, errors="replace").stdout


def _exists(sha: str) -> bool:
    return bool(sha) and sha != ZERO and subprocess.run(
        ["git", "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True).returncode == 0


def default_base() -> str:
    """A new branch is compared with origin/main's sha itself (a shallow clone's merge-base lies)."""
    for ref in ("refs/remotes/origin/main", "refs/remotes/origin/HEAD"):
        r = subprocess.run(["git", "rev-parse", "-q", "--verify", f"{ref}^{{commit}}"], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    return ""


def added_lines(base: str, head: str) -> List[Tuple[str, int, str]]:
    """(path, new line number, text) for every line the range adds."""
    out: List[Tuple[str, int, str]] = []
    if not base:                                  # no base at all: everything in HEAD is added
        base = git("hash-object", "-t", "tree", "/dev/null").strip()
    diff = git("diff", "--unified=0", "--no-color", "--no-ext-diff", "--no-renames", base, head)
    path, ln = None, 0
    for l in diff.splitlines():
        if l.startswith("+++ "):
            p = l[4:]
            if p.startswith('"') and p.endswith('"'):
                p = p[1:-1]
            path = None if p == "/dev/null" else (p[2:] if p.startswith("b/") else p)
        elif l.startswith("@@"):
            m = re.search(r"\+(\d+)", l)
            ln = int(m.group(1)) if m else 0
        elif l.startswith("+") and path is not None:
            out.append((path, ln, l[1:]))
            ln += 1
    return out


def commit_messages(base: str, head: str) -> List[Tuple[str, str]]:
    spec = [f"{base}..{head}"] if base else [head, "--not", "--remotes"]
    raw = git("log", "--format=%H%x00%B%x01", *spec)
    out = []
    for chunk in raw.split("\x01"):
        chunk = chunk.strip("\n")
        if "\x00" in chunk:
            sha, msg = chunk.split("\x00", 1)
            out.append((sha.strip(), msg))
    return out


def tracked_lines() -> Iterable[Tuple[str, int, str]]:
    for path in git("ls-files", "-z").split("\0"):
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue
        for i, l in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            yield path, i, l


# --------------------------------------------------------------------------- scan

def scan(lines: Iterable[Tuple[str, int, str]], msgs: Iterable[Tuple[str, str]], pats: Set[str],
         baseline: Set[str]) -> Tuple[List[str], Dict[str, Set[str]]]:
    """(blocking hits as 'where: token', every (path -> tokens) seen in files)."""
    hits: List[str] = []
    seen: Dict[str, Set[str]] = {}
    for path, ln, text in lines:
        for t in line_hits(text, pats):
            seen.setdefault(path, set()).add(t)
            if baseline_key(path, t) not in baseline:
                hits.append(f"{path}:{ln}: {t}")
    for sha, msg in msgs:
        for i, text in enumerate(msg.splitlines(), 1):
            for t in line_hits(text, pats):
                hits.append(f"commit {sha[:8]} message line {i}: {t}")
    return hits, seen


def ranges_from_stdin(stdin: str) -> List[Tuple[str, str]]:
    out = []
    for line in stdin.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        _lref, lsha, _rref, rsha = parts[:4]
        if lsha == ZERO:
            continue                                  # a deletion pushes no content
        base = rsha if _exists(rsha) else default_base()
        out.append((base, lsha))
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--pre-push", action="store_true")
    g.add_argument("--range", nargs=2, metavar=("BASE", "HEAD"))
    g.add_argument("--all-files", action="store_true")
    ap.add_argument("--write-baseline", action="store_true", help="with --all-files: accept every current hit")
    ap.add_argument("--baseline", default=BASELINE_FILE)
    a = ap.parse_args(argv)

    names_file = os.environ.get("NAME_SCAN_NAMES_FILE")
    if names_file:
        names, used = set(_lines(names_file)), ["NAME_SCAN_NAMES_FILE"]
    else:
        names, used = live_names()
    if not names:
        print("name scan: no private name source readable (register, contacts, people API) - "
              "nothing to check against, passing", file=sys.stderr)
        return 0
    allow = _lines(ALLOW_FILE) + _lines(os.environ.get("NAME_SCAN_LOCAL_ALLOW")
                                        or os.path.join(_orch_dir(), "config", "name-scan.allow"))
    pats = patterns(names, owner_names(), allow)
    baseline = set() if a.write_baseline else load_baseline(a.baseline)

    if a.all_files:
        hits, seen = scan(tracked_lines(), [], pats, baseline)
        if a.write_baseline:
            keys = sorted({baseline_key(p, t) for p, ts in seen.items() for t in ts})
            with open(a.baseline, "w", encoding="utf-8") as f:
                f.write("# Accepted pre-existing real-name hits: sha256(path + NUL + lowercased token), never a name.\n"
                        "# Written by scripts/scan_real_names.py --all-files --write-baseline. Burn it down; never grow it\n"
                        "# to hide a new hit: rename the person to a fictional one instead.\n")
                f.writelines(k + "\n" for k in keys)
            print(f"name scan: wrote {len(keys)} baseline entries to {a.baseline}", file=sys.stderr)
            return 0
        what = "every tracked file"
    else:
        rngs = [tuple(a.range)] if a.range else ranges_from_stdin(sys.stdin.read())
        hits = []
        for base, head in rngs:
            h, _ = scan(added_lines(base, head), commit_messages(base, head), pats, baseline)
            hits += h
        what = f"{len(rngs)} pushed ref(s)"
    if hits:
        print(f"name scan: REFUSED: {len(hits)} real name(s) in {what} (sources: {', '.join(used)}):", file=sys.stderr)
        for h in hits:
            print(f"  {h}", file=sys.stderr)
        print("name scan: use a fictional name (Morgan Ellis, Example Corp). A common word that is not a person goes in "
              "scripts/real_names.allow; a person-shaped false positive goes in the LOCAL "
              "<ORCHESTRA_DIR>/config/name-scan.allow, never in the repo.", file=sys.stderr)
        return 1
    print(f"name scan: {what} clean against {len(pats)} name token(s) from {', '.join(used)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
