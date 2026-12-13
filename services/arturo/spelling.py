# spelling.py — the spelling lexicon: names the caller corrected, applied to every transcript line after that.
#
# GPT-Live writes the caller's transcript itself and takes no vocabulary or keyterms (docs fetched 2026-12-13), so a
# name it mis-hears ("Zor Bix" for "Zorbix") is fixed on DISPLAY: the native server runs each transcript frame through
# apply() before it leaves (live pane, phone, saved call json, thread), and finalize_from_client runs the whole call
# through it once more (lines from before the correction). The aim is not "right the first time"; it is "never wrong
# again after the caller corrected it".
#
# One install state file, <ORCHESTRA_DIR>/state/arturo/spelling.json:
#   {"version": 1, "entries": [{"term": "Zorbix", "heard": ["Zor Bix"], "note": "one word", "source": "...",
#                               "updated": "<iso>"}]}
# `term` is the written form; `heard` are exact mis-hearings (matched whole-word, any case, space or hyphen between
# words). On top of those a guarded fuzzy match catches a NEW mis-hearing of a known term. Its guards, each there
# because a looser version rewrote a real phrase in saved calls:
#   - 1-3 word windows inside one line, never across punctuation, never part of an identifier (next to _ @ / or a dot
#     inside a name), never a single-letter word (spelled-out letters), exact forms included;
#   - a fuzzy window (and a split term re-joined) must be written like a name: one word with a capital inside it
#     ("InnoSwift"), or every word of several capitalised ("Quell Brix"); "the Marines" never becomes a term one edit
#     away, "let us" never becomes "Letus";
#   - no stopword, no contraction ("what's up" is not a chat app); a trailing possessive 's stays outside the fix;
#   - same first letter, length within one letter, term of >= 5 letters;
#   - a single word that extends the term ("orchestral") is an inflection, not a mis-hearing;
#   - edit distance (with adjacent swaps) <= 1 at display time (a single word only for a term of >= 7 letters), and
#     <= 2 for a multi-word window only when HARVESTING the correcting call's own lines, whose finds are then saved as
#     exact `heard` forms ("notify" and "codes" sit 2 edits from real product names);
#   - a case-only fix only for a CamelCase term (a plain word is never capitalised).
# Nothing here raises into a call: an unreadable file is an empty lexicon.
import fcntl
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

FILE_NAME = "spelling.json"
MAX_ENTRIES = 200
MAX_HEARD = 12
MAX_WINDOW = 3
FUZZY_MIN_LEN = 5                  # a shorter term only gets its exact heard forms
SINGLE_WORD_MIN_LEN = 7            # a one-word fuzzy match needs a term this long
STOP = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "do", "for", "from", "he", "i", "if", "in", "is", "it",
    "me", "my", "no", "not", "of", "on", "or", "our", "she", "so", "the", "they", "this", "that", "to", "up", "us",
    "was", "we", "you", "your",
})
_TOKEN = re.compile(r"[^\W_]+(?:['’][^\W_]+)?")
_GAP = re.compile(r"[ \t]*-?[ \t]*")
_POSSESSIVE = re.compile(r"['’]s$", re.I)
_JOINERS = frozenset("_@/\\")


def _inside_word(text, start, end):
    """True when [start, end) is part of a longer identifier: next to _ @ / \\ or a dot inside a name (a domain)."""
    before = text[start - 1] if start > 0 else ""
    after = text[end] if end < len(text) else ""
    if before in _JOINERS or after in _JOINERS:
        return True
    if after == "." and end + 1 < len(text) and text[end + 1].isalnum():
        return True
    return before == "." and start > 1 and text[start - 2].isalnum()


def path_for(state_dir):
    """The lexicon file under an install's arturo state dir (<ORCHESTRA_DIR>/state/arturo)."""
    return Path(state_dir) / FILE_NAME


def key(text):
    """Letters and digits only, case-folded: what two spellings are compared on."""
    return "".join(ch for ch in (text or "").casefold() if ch.isalnum())


def osa(a, b):
    """Edit distance with adjacent transposition (optimal string alignment)."""
    if a == b:
        return 0
    prev2, prev = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (a[i - 1] != b[j - 1]))
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[-1]


def _is_split(form):
    """A heard form of several words: "zor tek" for ZorTek is an explicit alias even though its letters are the term's."""
    return len(_TOKEN.findall(form or "")) > 1


def _clean_entries(raw):
    out = []
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict) or not isinstance(e.get("term"), str) or not key(e["term"]):
            continue
        heard = [h for h in e.get("heard") or [] if isinstance(h, str) and key(h)
                 and (key(h) != key(e["term"]) or _is_split(h))]
        out.append({**e, "term": e["term"].strip(), "heard": heard[:MAX_HEARD]})
    return out[:MAX_ENTRIES]


def load(path):
    """The entries in the lexicon file; [] when it is missing or unreadable."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return []
    return _clean_entries(data.get("entries") if isinstance(data, dict) else None)


class Matcher:
    """The compiled form of a set of entries: exact forms by key, fuzzy candidates by first letter."""

    def __init__(self, entries):
        self.entries = _clean_entries(entries)
        self.exact = {}                                   # key -> (term, is the term's own key: re-joined only as a name)
        self.splits = set()                               # word sequences the caller confirmed ("zor", "tek"): any case
        self.fuzzy = {}                                   # first letter -> [(term key, term)]
        for e in self.entries:
            t = e["term"]
            k = key(t)
            for h in e["heard"]:
                if key(h) != k:
                    self.exact.setdefault(key(h), (t, False))
                else:
                    self.splits.add(tuple(key(w) for w in _TOKEN.findall(h)))
            self.exact[k] = (t, True)
            if len(k) >= FUZZY_MIN_LEN:
                self.fuzzy.setdefault(k[0], []).append((k, t))

    def __bool__(self):
        return bool(self.entries)

    def find(self, text, harvest_term=None):
        """Non-overlapping fixes in `text` as [(start, end, term)]. With `harvest_term`, only that term is looked for,
        with the harvest budget (2 edits for a multi-word window) instead of the display budget."""
        toks = [(m.start(), m.end(), m.group()) for m in _TOKEN.finditer(text or "")]
        hits = []
        for i in range(len(toks)):
            for w in range(1, MAX_WINDOW + 1):
                if i + w > len(toks):
                    break
                if w > 1 and not _GAP.fullmatch(text[toks[i + w - 2][1]:toks[i + w - 1][0]]):
                    break                                 # never across punctuation
                hit = self._window(text, toks[i:i + w], harvest_term)
                if hit:
                    hits.append(hit)
        hits.sort(key=lambda h: (h[3], h[1] - h[0]))     # best distance, then the shortest span
        kept = []
        for h in hits:
            if all(h[1] <= k[0] or h[0] >= k[1] for k in kept):
                kept.append(h)
        return sorted((s, e, t) for s, e, t, _ in kept)

    def _window(self, text, toks, harvest_term):
        start, end = toks[0][0], toks[-1][1]
        words = [t[2] for t in toks]
        if _POSSESSIVE.search(words[-1]) and len(words[-1]) > 2:
            words[-1], end = words[-1][:-2], end - 2      # "Zorbix's": the 's stays as it was
        span = text[start:end]
        if any("'" in w or "’" in w for w in words):      # a contraction is never a name
            return None
        if _inside_word(text, start, toks[-1][1]):
            return None
        multi = len(words) > 1
        if multi and any(len(x) == 1 for x in words):    # spelled-out letters ("Zor B I X")
            return None
        k = "".join(key(w) for w in words)
        if not k:
            return None
        if harvest_term is None:
            found = self.exact.get(k)
            if found:
                term, own = found
                camel = any(c.isupper() for c in term[1:])
                if span == term or (own and not multi and not camel):
                    return None                           # already right, or a case-only change to a plain word
                if (own and multi and tuple(key(w) for w in words) not in self.splits
                        and (any(x.casefold() in STOP for x in words) or not self._name_shaped(words))):
                    return None                           # a split term re-joined only as a name, or as confirmed
                return start, end, term, 0
        if any(x.casefold() in STOP for x in words):
            return None
        if not self._name_shaped(words):
            return None
        if harvest_term is not None:
            cands = [(key(harvest_term), harvest_term)] if key(harvest_term)[:1] == k[:1] else []
        else:
            cands = self.fuzzy.get(k[0], ())
        for tk, term in cands:
            if len(tk) < FUZZY_MIN_LEN or abs(len(k) - len(tk)) > 1:
                continue
            if not multi and (k.startswith(tk) or tk.startswith(k)):
                continue                                  # an inflection or a compound, not a mis-hearing
            if multi:
                limit = 2 if harvest_term is not None else 1
            else:
                limit = 1 if len(tk) >= SINGLE_WORD_MIN_LEN else 0
            d = osa(k, tk)
            if 0 < d <= limit:
                return start, end, term, d
        return None

    @staticmethod
    def _name_shaped(words):
        """Written the way a transcriber writes a name it does not know, never an ordinary word: one word with a capital
        inside it ("InnoSwift"; "Marines", "marines" or "MARINES" never), or every word of several capitalised ("Quell Brix")."""
        if not any(c.islower() for w in words for c in w):
            return False                                  # ALL CAPS says nothing about names
        if len(words) == 1:
            return any(c.isupper() for c in words[0][1:])
        return all(w[:1].isupper() for w in words)

    def apply(self, text):
        """`text` with every known mis-hearing replaced by its term; unchanged when nothing matches."""
        if not self.entries or not isinstance(text, str) or not text:
            return text
        out = text
        for s, e, term in reversed(self.find(text)):
            span = text[s:e]
            fixed = term.upper() if span.isupper() and sum(c.isalpha() for c in span) > 1 else term
            out = out[:s] + fixed + out[e:]
        return out


def apply(text, entries):
    """One-off apply() over a list of entries (tests, scripts). Callers on a hot path keep a Lexicon."""
    return Matcher(entries).apply(text)


def harvest(rows, term, known=()):
    """The ways `term` was mis-written in `rows` (this call's lines) that are not known yet: windows within the harvest
    budget, as they appeared, de-duplicated by key. A split or re-cased term ("Zor Bix", "zorbix") is not harvested:
    the term's own key already matches it."""
    m = Matcher([{"term": term, "heard": []}])
    seen = {key(term)} | {key(h) for h in known}
    out = []
    for row in rows:
        if not isinstance(row, str):
            continue
        for s, e, _t in m.find(row, harvest_term=term):
            form = row[s:e]
            if key(form) not in seen:
                seen.add(key(form))
                out.append(form)
    return out


def valid_heard(form):
    """A heard form worth keeping: some letters, at most MAX_WINDOW words, no stopword alone, and no single word under
    3 letters (an explicitly given short alias like "Veks" is kept: it only ever matches exactly)."""
    words = _TOKEN.findall(form or "")
    if not words or len(words) > MAX_WINDOW or len(form) > 60:
        return False
    if len(words) == 1 and (len(key(words[0])) < 3 or words[0].casefold() in STOP):
        return False
    return not all(w.casefold() in STOP for w in words)


def save_entry(path, term, heard=(), note="", source="", keep_term=False):
    """Add or extend the entry for `term` (matched on key) and write the file atomically under a lock. Returns
    (entry, added heard forms). `keep_term`: only add heard forms to an existing entry, never re-case its term (a
    harvest must not undo a newer correction). Raises ValueError on an unusable term, OSError on an unwritable dir."""
    term = (term or "").strip()
    if not key(term) or len(term) > 40 or not any(c.isalpha() for c in term):
        raise ValueError("a spelling needs a written form of 1-40 characters with letters")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            entries = load(path)
            entry = next((e for e in entries if key(e["term"]) == key(term)), None)
            if entry is None:
                if len(entries) >= MAX_ENTRIES:
                    raise ValueError(f"the spelling list is full ({MAX_ENTRIES})")
                entry = {"term": term, "heard": []}
                entries.append(entry)
            if not keep_term:
                entry["term"] = term                      # the newest written form wins (case included)
            have = {key(h) for h in entry["heard"]}
            added = []
            for h in heard or ():
                h = (h or "").strip() if isinstance(h, str) else ""
                if key(h) == key(term) and not _is_split(h):
                    continue                              # the term itself (any case) is implied
                if valid_heard(h) and key(h) not in have and len(entry["heard"]) < MAX_HEARD:
                    entry["heard"].append(h)
                    have.add(key(h))
                    added.append(h)
            if note:
                entry["note"] = str(note)[:200]
            if source:
                entry["source"] = str(source)[:80]
            entry["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps({"version": 1, "entries": entries}, indent=1, ensure_ascii=False))
            os.replace(tmp, path)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    return entry, added


class Lexicon:
    """A lexicon file, re-read when it changes (one stat per call at most every `recheck_s`)."""

    def __init__(self, path, recheck_s=0.0):
        self.path = Path(path)
        self.recheck_s = recheck_s
        self._stamp = None
        self._checked = 0.0
        self.matcher = Matcher([])

    def current(self, force=False):
        now = time.monotonic()
        if not force and self.recheck_s and now - self._checked < self.recheck_s:
            return self.matcher
        self._checked = now
        try:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = None
        if force or stamp != self._stamp:
            self._stamp = stamp
            self.matcher = Matcher(load(self.path) if stamp else [])
        return self.matcher

    def apply(self, text):
        return self.current().apply(text)


def instruction_line(entries):
    """One line for the live model's instructions: how to write the names the caller corrected."""
    entries = _clean_entries(entries)
    if not entries:
        return ""
    names = []
    for e in entries[:40]:
        note = f" ({e['note']})" if e.get("note") else ""
        names.append(f"{e['term']}{note}")
    return "Spellings the caller corrected; always write these names exactly so: " + "; ".join(names) + "."


def _calls_turns(calls_dir, newest):
    files = sorted(Path(calls_dir).glob("vc_*.json"), key=lambda p: p.stat().st_mtime)[-newest:]
    for f in files:
        try:
            turns = json.loads(f.read_text()).get("turns") or []
        except (OSError, ValueError, AttributeError):
            continue
        for t in turns:
            if isinstance(t, dict) and t.get("role") in ("user", "arturo") and isinstance(t.get("text"), str):
                yield f.name, t


def main(argv=None):
    """Dev checks against an install's saved calls (read-only):
      check  [--calls N]   every span the lexicon would change in the newest N saved calls (the false-positive check)
      replay <call json>   a saved call's lines before -> after, and the count of lines changed"""
    import argparse
    from collections import Counter
    root = Path(os.environ.get("ORCHESTRA_DIR") or Path.home() / ".orchestra") / "state"
    ap = argparse.ArgumentParser(prog="python3 -m services.arturo.spelling")
    ap.add_argument("cmd", choices=("check", "replay"))
    ap.add_argument("call", nargs="?")
    ap.add_argument("--calls", type=int, default=50)
    ap.add_argument("--lexicon", default=str(path_for(root / "arturo")))
    a = ap.parse_args(argv)
    m = Matcher(load(a.lexicon))
    if a.cmd == "check":
        spans, files, lines = Counter(), {}, 0
        for name, t in _calls_turns(root / "voice-calls", a.calls):
            lines += 1
            for s, e, term in m.find(t["text"]):
                k = (t["text"][s:e], term)
                spans[k] += 1
                files.setdefault(k, set()).add(name)
        print(f"{len(m.entries)} terms, {lines} lines in the newest {a.calls} calls")
        for (span, term), n in sorted(spans.items()):
            print(f"  {span!r} -> {term}  x{n}  in {len(files[(span, term)])} call(s)")
        return 0
    turns = json.loads(Path(a.call).read_text()).get("turns") or []
    changed = 0
    for t in turns:
        if isinstance(t, dict) and t.get("role") in ("user", "arturo") and isinstance(t.get("text"), str):
            fixed = m.apply(t["text"])
            if fixed != t["text"]:
                changed += 1
                print(f"- {t['role']}: {t['text']}\n+ {t['role']}: {fixed}")
    print(f"{changed} line(s) changed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
