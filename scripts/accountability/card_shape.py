"""Offer-first card shape, shared by every source of obligations (gm contract v2 #5).

The push title IS the offer ("Osman Khan: want an agent to draft the API docs by Tue?").
The body opens with the fleet-mandated decide-by line, then the obligation, then the real
message / transcript evidence from each source. Cards go to the owner's own phone, so the
evidence carries the real text (collapsed, capped); nothing from here is mailed or logged.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List, Optional

TEXT_CAP = 500
TITLE_OFFER_CHARS = 70
TURNAROUND = "within 2 hours"
BACK_BEFORE_DUE_S = 2 * 3600
OFFER_OPTIONS = ["Yes", "Not now"]  # approval.py splits --options on commas
RESULT_OPTIONS = ["Looks good", "Needs changes"]              # finished work, nothing to send
REPLY_OPTIONS_ARMED = ["Send this reply", "Edit", "Not now"]   # a send path exists: one send per tap
# No send path yet: the owner sends it. Never a dead-end "Got it" (Shaw 2026-12-01); the first
# option names the person. Callers pass work-specific options (next steps) when they have them.
REPLY_OPTIONS_MANUAL = ["I sent it to {first}", "Change the reply", "Not now"]
OPTION_CHARS = 40
MAX_OPTIONS = 4
REMINDER_OPTIONS = ["Done", "Still open", "Drop it"]
_CHANNEL = {"whatsapp": "WhatsApp", "imessage": "iMessage", "sms": "SMS", "email": "Email",
            "gmail": "Email", "postcall": "Call", "call": "Call"}


def channel_label(source: str) -> str:
    """'intake:whatsapp' -> WhatsApp, 'postcall' -> Call."""
    s = (source or "").lower()
    key = s.split(":", 1)[1] if ":" in s else s
    return _CHANNEL.get(key, _CHANNEL.get(s, (key or "message").title()))


def when_label(ts, tz: str) -> str:
    from zoneinfo import ZoneInfo
    if not ts:
        return "time unknown"
    return datetime.fromtimestamp(int(ts), ZoneInfo(tz)).strftime("%a %b %-d, %-I:%M %p")


def back_by(due_ts, *, now: float, tz: str) -> str:
    """When the agent's work comes back: two hours before the due time, never a time already past."""
    if due_ts:
        ready = int(due_ts) - BACK_BEFORE_DUE_S
        if ready > now:
            return "by " + when_label(ready, tz)
    return TURNAROUND


def _owner_names(names: Optional[List[str]]) -> List[str]:
    import os
    if names is None:
        names = [n for n in (os.environ.get("OWNER_NAMES") or "").split(",")]
    return sorted((n.strip() for n in names if n and n.strip()), key=len, reverse=True)


def short_offer(work: str, owner_names: Optional[List[str]] = None, cap: int = TITLE_OFFER_CHARS) -> str:
    """The push names the offer, not its full spec: drop a "for <owner> ..." tail (whole name only,
    so "for Ownerly" stays), then a trailing parenthetical. Never cuts to nothing."""
    out = work.strip()
    names = _owner_names(owner_names)
    if names:
        m = re.search(r"\s+for\s+(?:" + "|".join(re.escape(n) for n in names) + r")(?!\w)", out, re.I)
        if m and out[:m.start()].strip():
            out = out[:m.start()]
    m = re.search(r"\s+\([^()]*\)\s*$", out)          # a TRAILING parenthetical only
    if m and out[:m.start()].strip():
        out = out[:m.start()]
    out = out.strip().rstrip(".,;:") or work.strip()
    if len(out) > cap:
        out = out[:cap].rsplit(" ", 1)[0] + "…"
    return out


def collapse(text: str, cap: int = TEXT_CAP) -> str:
    t = re.sub(r"\s+", " ", (text or "").strip())
    return t if len(t) <= cap else t[: cap - 1].rstrip() + "…"


def conversation_block(item: Dict[str, Any], *, tz: str, index: Optional[int] = None) -> str:
    """`**[n. ]sender** · channel · local time` then `label — "real text"`."""
    lead = f"{index}. " if index else ""
    header = (f"**{lead}{item.get('sender') or 'unknown sender'}** · "
              f"{channel_label(item.get('source'))} · {when_label(item.get('ts'), tz)}")
    text = collapse(item.get("text") or item.get("excerpt") or "")
    quoted = f"“{text}”" if text else "(no text captured)"
    label = item.get("label")
    return f"{header}\n{label} — {quoted}" if label else f"{header}\n{quoted}"


def _obligation_line(row: Dict[str, Any]) -> str:
    direction = row.get("direction")
    if direction == "owed":
        verb = f"{row.get('person') or 'Someone'} owes you"
    else:
        verb = "You promised" if direction == "promised" else "You were asked"
    due = f" (by {row['by_when']})" if row.get("by_when") else ""
    return f"{verb}: {row['what']}{due}"


_NO_NAMES = {"someone", "someone you mentioned", "unknown"}


def person_label(person: Optional[str]) -> Optional[str]:
    """The counterpart's name for a title, or None when there is no real name: blank, punctuation
    only (a chat named "."), or the neutral placeholder. A title never shows an empty name slot."""
    s = (person or "").strip()
    if not re.search(r"[^\W_]", s) or s.lower() in _NO_NAMES:
        return None
    return s


def offer_card(row: Dict[str, Any], evidence: List[Dict[str, Any]], *, decide_by: str,
               tz: str) -> Dict[str, Any]:
    offer = (row.get("offer") or "").strip()
    person = person_label(row.get("person"))
    if person is None:
        title = offer[:1].upper() + offer[1:]
    else:
        title = offer if re.match(re.escape(person) + r"\b", offer, re.I) else f"{person}: {offer}"
    if not title.endswith("?"):
        title += "?"
    agent = row.get("owning_agent") or "an agent"
    parts = [f"Decide by: {decide_by} · If no answer: it stays on your list and no agent starts"
             f" · Cost of waiting: you do it yourself",
             "", _obligation_line(row),
             f"Yes hands it to {agent}; the finished work comes back to you here."]
    if evidence:
        parts += ["", "What was said:"]
        parts += [conversation_block(e, tz=tz) for e in evidence]
    return {"question": title, "summary": "\n".join(parts), "options": list(OFFER_OPTIONS)}


def reminder_card(row: Dict[str, Any], evidence: List[Dict[str, Any]], *, decide_by: str,
                  tz: str) -> Dict[str, Any]:
    """One reminder when an open obligation passes its deadline (any direction)."""
    person = person_label(row.get("person")) or "someone"
    if row.get("direction") == "owed":
        title = f"Overdue: {person} owes you {row['what']}"
        cost = "it slips further"
    else:
        title = f"Overdue: {row['what']} (for {person})"
        cost = f"{person} waits longer"
    parts = [f"Decide by: {decide_by} · If no answer: it stays on your list and is re-sent in 3 days"
             f" · Cost of waiting: {cost}", "", _obligation_line(row)]
    if evidence:
        parts += ["", "What was said:"]
        parts += [conversation_block(e, tz=tz) for e in evidence]
    return {"question": title, "summary": "\n".join(parts), "options": list(REMINDER_OPTIONS)}


def first_name(person: Optional[str]) -> str:
    return (person or "").split()[0] if (person or "").split() else "them"


def is_local_path(link: str) -> bool:
    """A server path the owner cannot open from his phone."""
    return (link or "").strip().startswith(("/", "~", "file:"))


def clean_options(options: List[str]) -> List[str]:
    """approval.py splits --options on commas; keep labels short, distinct and few."""
    out: List[str] = []
    for o in options:
        o = re.sub(r"\s+", " ", (o or "").replace(",", " ")).strip()[:OPTION_CHARS].strip()
        if o and o.lower() not in {x.lower() for x in out}:
            out.append(o)
    return out[:MAX_OPTIONS]


def result_card(row: Dict[str, Any], *, summary: str, link: str = "", reply_text: str = "",
                reply_channel: str = "", decide_by: str, send_armed: bool = False,
                options: Optional[List[str]] = None) -> Dict[str, Any]:
    """ONE card: the finished work and, when a message spawned it, the exact reply text.
    With a send path armed, "Send this reply" approves that exact text (one send per tap);
    without one the card says so and the owner sends it themselves.
    Armed (#763): the summary OPENS with "Reply: <exact text>" + a blank line, because a card
    filed with --send-payload is refused unless what Shaw reads first is exactly what is signed."""
    parts = [f"Decide by: {decide_by} \u00b7 If no answer: the work waits for you here"
             f" \u00b7 Cost of waiting: {row.get('person') or 'they'} waits longer",
             "", _obligation_line(row), "", f"Finished work: {summary}"]
    if link and not is_local_path(link):
        parts.append(f"Where: {link}")
    given = options
    options = list(RESULT_OPTIONS)
    if reply_text and send_armed:
        parts = [f"Reply: {reply_text}", ""] + parts + [
            "", f"Reply to {row.get('person')} on {reply_channel or 'the same channel'}: the text at the top."]
        options = list(REPLY_OPTIONS_ARMED)
    elif reply_text:
        parts += ["", f"Reply to {row.get('person')} on {reply_channel or 'the same channel'}"
                  " (sending from here is not switched on yet: copy it and send it yourself):",
                  reply_text]
        options = [o.format(first=first_name(row.get("person"))) for o in REPLY_OPTIONS_MANUAL]
    if given:
        options = list(given)
        if reply_text and send_armed and REPLY_OPTIONS_ARMED[0] not in options:
            options = [REPLY_OPTIONS_ARMED[0]] + options   # an armed card always offers the send first
    return {"question": f"Done: {row['what']} \u2014 review?", "summary": "\n".join(parts),
            "options": clean_options(options)}
