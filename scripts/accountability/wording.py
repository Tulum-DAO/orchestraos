"""Wording the owner reads: relative day words pinned to a date, and his own name as "you".

absolutize(): "tomorrow" in a line extracted on Dec 9 means Dec 10, and it stops being true the next
day. It is pinned once, against the sighting time, in the owner's zone: "tomorrow morning" ->
"Thu Dec 10 morning". Returns the new text and the deadline it named (YYYY-MM-DD) or None: only a
forward word (today, tonight, tomorrow) names a deadline; "yesterday" / "this morning" are pinned in
the text but are references, never a by-when. Left alone: a capitalised word mid-sentence (a name
such as a show), a possessive ("today's numbers"), "the day after/before tomorrow", and anything
inside double quotes.

strip_days(): the same words and the pinned labels removed, for matching (ledger._norm_what).

second_person(): briefs are read by the owner, so "Dana will take <owner>'s call" reads "Dana will
take your call". The owner's spellings come from OWNER_NAMES (private config), never from code. A
bare spelling followed by another capitalised name ("<first> Lomax") is someone else.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

# word -> (days from the sighting, part of day kept in the text, names a deadline)
_RELATIVE = {
    "this morning": (0, "morning", False), "this afternoon": (0, "afternoon", True),
    "this evening": (0, "evening", True), "tonight": (0, "evening", True), "today": (0, "", True),
    "tomorrow": (1, "", True), "yesterday": (-1, "", False),
}
_REL_RE = re.compile(r"(?<![\w-])(this morning|this afternoon|this evening|tonight|today|tomorrow|yesterday)"
                     r"(?!['’]s)(?![\w-])", re.I)
_AFTER_BEFORE = re.compile(r"day (?:after|before)\s+$", re.I)
_DAY_LABEL = re.compile(r"\b(?:mon|tue|wed|thu|fri|sat|sun) (?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
                        r" \d{1,2}(?: (?:morning|afternoon|evening))?\b", re.I)


def _zone(tz: Optional[str]) -> ZoneInfo:
    """The owner's zone: explicit, else OWNER_TZ, else his current location (the fleet's one source)."""
    if tz or os.environ.get("OWNER_TZ"):
        return ZoneInfo(tz or os.environ["OWNER_TZ"])
    try:
        with open(os.path.expanduser("~/.orchestra/state/shaw-location.json")) as f:
            return ZoneInfo(json.load(f).get("tz") or "America/New_York")
    except (OSError, ValueError):
        return ZoneInfo("America/New_York")


def _quoted_spans(text: str) -> List[Tuple[int, int]]:
    return [(m.start(), m.end()) for m in re.finditer(r"\"[^\"]*\"|“[^”]*”", text)]


def _skip(text: str, m: re.Match, quotes: List[Tuple[int, int]]) -> bool:
    if any(a <= m.start() < b for a, b in quotes):
        return True
    if _AFTER_BEFORE.search(text[:m.start()]):
        return True
    word = m.group(1)
    lead = text[:m.start()].rstrip()
    sentence_start = not lead or lead[-1] in ".:;!?—–-(\n"
    return word[0].isupper() and not sentence_start      # "the Today Show", a title mid-sentence


def absolutize(text: str, ts: Optional[int], tz: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """Pin relative day words to the date they meant at `ts`; return the first forward word's date."""
    if not text or ts is None or not _REL_RE.search(text):
        return text, None
    base = datetime.fromtimestamp(int(ts), _zone(tz))
    quotes = _quoted_spans(text)
    deadline: List[str] = []

    def sub(m: re.Match) -> str:
        if _skip(text, m, quotes):
            return m.group(0)
        days, part, forward = _RELATIVE[m.group(1).lower()]
        d = base + timedelta(days=days)
        if forward:
            deadline.append(d.strftime("%Y-%m-%d"))
        label = d.strftime("%a %b ") + str(d.day)
        return f"{label} {part}" if part else label

    return _REL_RE.sub(sub, text), (deadline[0] if deadline else None)


def strip_days(text: str) -> str:
    """Relative day words and pinned day labels removed (for similarity matching only)."""
    return _REL_RE.sub(" ", _DAY_LABEL.sub(" ", text or ""))


def owner_names() -> List[str]:
    names = [n.strip() for n in (os.environ.get("OWNER_NAMES") or "").split(",") if n.strip()]
    return sorted(set(names), key=len, reverse=True)      # the full name before the bare first name


NOT_SURNAMES = ("RunDay", "Runday", "IntentMagic", "ListMagic", "Sanctuary", "OrchestraOS", "Orchestra")

_VERBS = ("is:are has:have was:were does:do wants:want needs:need sends:send takes:take gets:get makes:make "
          "says:say goes:go asks:ask owes:owe knows:know thinks:think likes:like agrees:agree plans:plan "
          "promises:promise promised:promised").split()
_VERB_FIX = [(rf"\byou {a}\b", f"you {b}") for a, b in (v.split(":") for v in _VERBS) if a != b]


def second_person(text: str, names: Optional[List[str]] = None) -> str:
    """The owner's name -> you, his possessive -> your. No OWNER_NAMES: the text is unchanged."""
    names = owner_names() if names is None else names
    if not text or not names:
        return text
    alt = "|".join(re.escape(n) for n in names)
    # not the owner when another capitalised name or a hyphen follows ("<first> Lomax", "<first>-Lee"),
    # unless that word is a company or product, never a surname ("Show <first> RunDay's plan")
    orgs = "|".join(re.escape(o) for o in NOT_SURNAMES)
    not_other = rf"(?![-\w])(?!\s+(?!(?:{orgs})\b)[A-Z][a-z])"
    out = re.sub(rf"(?<![\w-])(?:{alt})(?:'s|’s)(?![\w-])", "your", text)
    out = re.sub(rf"(?<![\w-])(?:{alt}){not_other}", "you", out)
    for pat, rep in _VERB_FIX:
        out = re.sub(pat, rep, out, flags=re.I)
    if out != text and re.match(r"(you|your)\b", out):
        out = out[0].upper() + out[1:]
    return out
