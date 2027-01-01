"""Wording the owner reads: relative day words pinned to a date, and his own name as "you".

absolutize(): "tomorrow" in a line extracted on Dec 9 means Dec 10, and it stops being true the next
day. It is pinned once, against the sighting time, in the owner's zone: "tomorrow morning" ->
"Thu Dec 10 morning". Returns the new text and the date it named (YYYY-MM-DD), or None.

second_person(): briefs are read by the owner, so "Pat will take Pat Owner's call" reads "Pat will
take your call". The owner's spellings come from OWNER_NAMES (private config), never from code.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

# word -> (days from the sighting, part of day kept in the text)
_RELATIVE = [
    (r"this morning", 0, "morning"), (r"this afternoon", 0, "afternoon"), (r"this evening", 0, "evening"),
    (r"tonight", 0, "evening"), (r"today", 0, ""),
    (r"tomorrow", 1, ""), (r"yesterday", -1, ""),
]
_REL_RE = re.compile(r"\b(" + "|".join(w for w, _, _ in _RELATIVE) + r")\b", re.I)
_OFFSET = {w: (d, part) for w, d, part in _RELATIVE}


def _zone(tz: Optional[str]) -> ZoneInfo:
    return ZoneInfo(tz or os.environ.get("OWNER_TZ") or "America/Cancun")


def absolutize(text: str, ts: Optional[int], tz: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """Pin relative day words to the date they meant at `ts`. The first word's date is returned."""
    if not text or ts is None or not _REL_RE.search(text):
        return text, None
    base = datetime.fromtimestamp(int(ts), _zone(tz))
    first: List[str] = []

    def sub(m: re.Match) -> str:
        days, part = _OFFSET[m.group(1).lower()]
        d = base + timedelta(days=days)
        first.append(d.strftime("%Y-%m-%d"))
        label = d.strftime("%a %b ") + str(d.day)
        return f"{label} {part}" if part else label

    return _REL_RE.sub(sub, text), first[0]


def owner_names() -> List[str]:
    names = [n.strip() for n in (os.environ.get("OWNER_NAMES") or "").split(",") if n.strip()]
    return sorted(set(names), key=len, reverse=True)      # "Pat Owner" before "Pat"


_VERB_FIX = [(r"\byou is\b", "you are"), (r"\byou has\b", "you have"), (r"\byou was\b", "you were"),
             (r"\byou does\b", "you do"), (r"\byou wants\b", "you want"), (r"\byou needs\b", "you need")]


def second_person(text: str, names: Optional[List[str]] = None) -> str:
    """The owner's name -> you, his possessive -> your. No OWNER_NAMES: the text is unchanged."""
    names = owner_names() if names is None else names
    if not text or not names:
        return text
    alt = "|".join(re.escape(n) for n in names)
    out = re.sub(rf"\b(?:{alt})(?:'s|’s)(?=\W|$)", "your", text, flags=re.I)
    out = re.sub(rf"\b(?:{alt})\b", "you", out, flags=re.I)
    for pat, rep in _VERB_FIX:
        out = re.sub(pat, rep, out, flags=re.I)
    if out != text and re.match(r"(you|your)\b", out):
        out = out[0].upper() + out[1:]
    return out
