"""Tell the chats a card was answered from (gm ROUTE msg_3d3b0243, a defect Shaw reported).

A card's answer resumes its AUTHOR. The seat whose chat Shaw answered it in, and any seat that put the card id in
its own chat in the last day, learned nothing: Shaw asked gm for a secure form, gm showed him the card id, he
submitted it from gm's chat, and only the author heard.

Now a resolved card ALSO sends each of those seats one notice:

    [CARD RESOLVED apr_x] stored as NAME, submitted from your chat

The notice never carries a value: a secure form gives its stored NAME, any other card the option it was answered
with (a written answer is only "a written answer"). The author's resume is unchanged, and the author never gets a
notice too.

Who is told:
  - the chat it was answered from: the app sends `chat_seat` (the seat root of the open chat, or its tmux session;
    ios-watch-dev msg_914086f9) in the POST /secret-submit, /approval-answers or /questionnaires/<id>/submit body,
    absent when the card was answered outside a chat. It must name a registered, live seat; anything else is
    ignored.
  - any seat whose CURRENT Claude transcript has the card id in the seat's own words (an assistant text block)
    within the last 24 h. Mail it RECEIVED is not counted: that is not the seat surfacing the card. A seat that
    rotated since it showed the id is reached only through `chat_seat`.
"""
import json
import re
import time
from datetime import datetime

CHAT_SEAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SURFACED_WINDOW_S = 24 * 3600
#: A line longer than this is not read for a mention (a pasted blob, an image); the id is in short text.
MAX_LINE_BYTES = 4 * 1024 * 1024
ANSWER_MAX = 80


def chat_seat(data):
    """The `chat_seat` an app sent, or None when absent or not shaped like a seat or tmux session name."""
    v = data.get("chat_seat") if isinstance(data, dict) else None
    return v if isinstance(v, str) and CHAT_SEAT_RE.match(v) else None


def _ts(entry):
    raw = entry.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _assistant_text(entry):
    if entry.get("type") != "assistant":
        return ""
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")


def transcript_mentions(path, card_id, since):
    """True when a Claude transcript has `card_id` in an assistant text block stamped at or after `since` (epoch s)."""
    needle = card_id.encode("utf-8")
    try:
        with open(path, "rb") as f:
            for line in f:
                if needle not in line or len(line) > MAX_LINE_BYTES:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                t = _ts(entry)
                if t is not None and t >= since and card_id in _assistant_text(entry):
                    return True
    except OSError:
        return False
    return False


def notice_text(card_id, *, name=None, answer=None, written=False, from_chat=False):
    """The one-line notice. `name` = a secure form's stored name; `answer` = another card's option."""
    if name:
        what = f"stored as {name}"
    elif written:
        what = "answered with a written answer"
    elif answer:
        a = " ".join(str(answer).split())
        what = f"answered: {a[:ANSWER_MAX]}{'...' if len(a) > ANSWER_MAX else ''}"
    else:
        what = "answered"
    where = "submitted from your chat" if from_chat else "you showed this card in your chat"
    return f"[CARD RESOLVED {card_id}] {what}, {where}"


def _root(name):
    """A seat's lineage root: `gm-g12` and `gm` are one seat for "is this the author"."""
    import away
    return away.seat_root(str(name or ""))


def _retired(meta):
    return str((meta or {}).get("status") or "").lower() in ("retired", "dead", "archived")


def _chat_agent(chat, metas):
    """The live seat a `chat_seat` names: a tmux session first, else a seat whose root it is. None otherwise."""
    if not chat:
        return None
    if chat in metas and not _retired(metas[chat][1]):
        return metas[chat][0]
    for _session, (agent, meta) in sorted(metas.items()):
        if _root(agent) == chat and not _retired(meta):
            return agent
    return None


def recipients(card_id, author, chat, metas, find_transcript, now=None, window_s=SURFACED_WINDOW_S):
    """[(agent, from_chat)] to notify, the author excluded, each seat once.

    `metas` is the gateway's tmux session -> (agent, meta) map; `find_transcript(session, meta)` gives the seat's
    current Claude transcript path or None."""
    now = time.time() if now is None else now
    out, seen = [], {_root(author)}

    def add(agent, from_chat):
        r = _root(agent)
        if r and r not in seen:
            seen.add(r)
            out.append((agent, from_chat))
    agent = _chat_agent(chat, metas)
    if agent:
        add(agent, True)
    since = now - window_s
    for session, (agent, meta) in sorted(metas.items()):
        if _root(agent) in seen or _retired(meta):
            continue
        try:
            path = find_transcript(session, meta)
        except Exception:  # noqa: BLE001 — one seat's lookup failing never blocks the others
            path = None
        if path and transcript_mentions(path, card_id, since):
            add(agent, False)
    return out


def notify(card_id, author, chat, metas, find_transcript, send, *, name=None, answer=None, written=False,
           now=None):
    """Send each recipient its notice through `send(to_agent, subject, body)`. Returns [(agent, ok)]."""
    sent = []
    for agent, from_chat in recipients(card_id, author, chat, metas, find_transcript, now=now):
        text = notice_text(card_id, name=name, answer=answer, written=written, from_chat=from_chat)
        try:
            send(agent, text, text)
            sent.append((agent, True))
        except Exception:  # noqa: BLE001 — one failed send never stops the next
            sent.append((agent, False))
    return sent
