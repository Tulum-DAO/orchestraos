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
OFFER_OPTIONS = ["Yes", "Not now"]  # approval.py splits --options on commas
RESULT_OPTIONS = ["Looks good", "Needs changes"]              # finished work, nothing to send
REPLY_OPTIONS_ARMED = ["Send this reply", "Edit", "Not now"]   # a send path exists: one send per tap
REPLY_OPTIONS_MANUAL = ["Got it", "Edit", "Not now"]           # no send path yet: owner sends it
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
    verb = "You promised" if row.get("direction") == "promised" else "You were asked"
    due = f" (by {row['by_when']})" if row.get("by_when") else ""
    return f"{verb}: {row['what']}{due}"


def offer_card(row: Dict[str, Any], evidence: List[Dict[str, Any]], *, decide_by: str,
               tz: str) -> Dict[str, Any]:
    offer = (row.get("offer") or "").strip()
    person = row.get("person") or "Someone"
    title = offer if offer.lower().startswith(person.lower()) else f"{person}: {offer}"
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


def result_card(row: Dict[str, Any], *, summary: str, link: str = "", reply_text: str = "",
                reply_channel: str = "", decide_by: str, send_armed: bool = False) -> Dict[str, Any]:
    """ONE card: the finished work and, when a message spawned it, the exact reply text.
    With a send path armed, "Send this reply" approves that exact text (one send per tap);
    without one the card says so and the owner sends it themselves."""
    parts = [f"Decide by: {decide_by} \u00b7 If no answer: the work waits for you here"
             f" \u00b7 Cost of waiting: {row.get('person') or 'they'} waits longer",
             "", _obligation_line(row), "", f"Finished work: {summary}"]
    if link:
        parts.append(f"Where: {link}")
    options = list(RESULT_OPTIONS)
    if reply_text:
        how = ("" if send_armed else
               " (sending from here is not switched on yet: copy it and send it yourself)")
        parts += ["", f"Reply to {row.get('person')} on {reply_channel or 'the same channel'}{how}:",
                  reply_text]
        options = list(REPLY_OPTIONS_ARMED if send_armed else REPLY_OPTIONS_MANUAL)
    return {"question": f"Done: {row['what']} \u2014 review?", "summary": "\n".join(parts),
            "options": options}
