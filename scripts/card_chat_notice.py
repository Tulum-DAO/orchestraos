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
  - any seat whose Claude transcripts have the card id in the seat's own words (an assistant text block) within
    the last 24 h: the current transcript and every predecessor generation's whose session was live in that window
    (the identity DB's generations), so a rotation does not lose it. The live seat is told. Mail a seat RECEIVED is
    not counted: that is not the seat surfacing the card.
"""
import json
import os
import re
import time
from datetime import datetime

CHAT_SEAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SURFACED_WINDOW_S = 24 * 3600
#: A line longer than this is not read for a mention (a pasted blob, an image); the id is in short text.
MAX_LINE_BYTES = 4 * 1024 * 1024
READ_BLOCK = 1024 * 1024
#: Not a chat to tell: retired, and every status the identity store reads as parked (status_vocab._TO_PARKED).
NOT_LIVE = frozenset({"retired", "dead", "archived", "quiescent", "stopped", "killed", "offline", "n/a",
                      "retiring", "registered"})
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


def _batches_from_end(f, block=None):
    """The file's complete lines in batches, last batch first, each batch newest line first (bytes, no newline).
    A batch is what one block read completes. A line longer than MAX_LINE_BYTES loses its end (only its start is
    yielded, which no check below can read as a mention)."""
    block = block or READ_BLOCK
    f.seek(0, os.SEEK_END)
    pos, tail = f.tell(), b""
    while pos > 0:
        step = min(block, pos)
        pos -= step
        f.seek(pos)
        parts = (f.read(step) + tail).split(b"\n")
        tail = parts[0]
        if len(tail) > MAX_LINE_BYTES:
            tail = b""                  # an oversized line: never held whole
        batch = [x for x in reversed(parts[1:]) if x]
        if batch:
            yield batch
    if tail:
        yield [tail]


_SHORT_ID_RE = re.compile(r"^((?:apr|qnr)_[0-9a-f]{8})_([0-9]+)$")


def _id_forms(card_id):
    """(short, suffix): seats show a card by its short id ("apr_caa8652c", how gm named apr_caa8652c_37408041 to
    Shaw), and the apps open a card by it. (card_id, None) for any other shape."""
    m = _SHORT_ID_RE.match(card_id)
    return (m.group(1), m.group(2)) if m else (card_id, None)


def _mentions(text, card_id):
    """The card's full id or its short id, as a whole word: a longer id that starts with either is another card."""
    short, suffix = _id_forms(card_id)
    tail = f"(?:_{suffix})?" if suffix else ""
    return re.search(r"(?<![A-Za-z0-9_])" + re.escape(short) + tail + r"(?![A-Za-z0-9_])", text) is not None


def transcript_mentions(path, card_id, since):
    """True when a Claude transcript has `card_id` (as a whole id) in an assistant text block stamped at or after
    `since` (epoch s). Read from the END and stopped at the first entry older than `since`: a day's tail, not a
    whole session's file. A batch without the id costs one byte search and one timestamp read (its oldest line);
    a file not written since `since` is not opened."""
    needle = _id_forms(card_id)[0].encode("utf-8")
    try:
        if os.path.getmtime(path) < since:
            return False
        with open(path, "rb") as f:
            for batch in _batches_from_end(f):
                if not any(needle in line for line in batch):
                    for line in reversed(batch):            # its oldest stamped line
                        t = _ts_of_line(line)
                        if t is not None:
                            if _older(line, t, since):
                                return False
                            break
                    continue
                for line in batch:
                    if needle not in line or len(line) > MAX_LINE_BYTES:
                        t = _ts_of_line(line)
                        if t is not None and _older(line, t, since):
                            return False
                        continue
                    try:
                        entry = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(entry, dict):
                        continue
                    t = _ts(entry)
                    if t is not None and t < since:
                        return False
                    if t is not None and _mentions(_assistant_text(entry), card_id):
                        return True
    except OSError:
        return False
    return False


_TS_RE = re.compile(rb'"timestamp"\s*:\s*"([^"]{10,40})"')


def _older(line, quick, since):
    """True when the entry is older than `since`. The quick read is only a hint (a nested record's stamp can sit
    after the entry's own): a stop is confirmed on the parsed entry's top-level timestamp, one parse per stop."""
    if quick >= since:
        return False
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):
        return True                     # unparseable (an oversized line's start): the quick read stands
    t = _ts(entry) if isinstance(entry, dict) else None
    return quick < since if t is None else t < since


def _ts_of_line(line):
    """An entry's timestamp without parsing the line: the LAST "timestamp" key (a transcript entry's own comes
    after its message, so a timestamp quoted inside the message is not taken for it)."""
    found = _TS_RE.findall(line)
    return _ts({"timestamp": found[-1].decode("ascii", "replace")}) if found else None


def notice_text(card_id, *, name=None, answer=None, written=False, note=False, from_chat=False):
    """The one-line notice. `name` = a secure form's stored name; `answer` = another card's button; `note` = words
    came with the button (never shown)."""
    if name:
        what = f"stored as {name}"
    elif written:
        what = "answered with a written answer"
    elif answer:
        a = " ".join(str(answer).split())
        what = f"answered: {a[:ANSWER_MAX]}{'...' if len(a) > ANSWER_MAX else ''}"
        if note:
            what += " (with a written note)"
    else:
        what = "answered"
    where = "submitted from your chat" if from_chat else "you showed this card in your chat"
    return f"[CARD RESOLVED {card_id}] {what}, {where}"


def _root(name):
    """A seat's lineage root: `gm-g12` and `gm` are one seat for "is this the author"."""
    import away
    return away.seat_root(str(name or ""))


def _live(session, meta, live_sessions):
    """A seat to tell: its status is not retired or parked, and its tmux session is up (when that is known)."""
    if str((meta or {}).get("status") or "").lower() in NOT_LIVE:
        return False
    return live_sessions is None or session in live_sessions


def _chat_agent(chat, metas, live_sessions=None):
    """The live seat a `chat_seat` names: a tmux session first, else a seat whose root it is. None otherwise."""
    if not chat:
        return None
    if chat in metas and _live(chat, metas[chat][1], live_sessions):
        return metas[chat][0]
    for session, (agent, meta) in sorted(metas.items()):
        if _root(agent) == chat and _live(session, meta, live_sessions):
            return agent
    return None


def recipients(card_id, author, chat, metas, find_transcripts, now=None, window_s=SURFACED_WINDOW_S,
               live_sessions=None):
    """[(agent, from_chat)] to notify, the author excluded, each seat once.

    `metas` is the gateway's tmux session -> (agent, meta) map; `find_transcripts(session, agent, meta)` gives the
    Claude transcripts of the seat's whole lineage written inside the window (the current one and every
    predecessor's: gm rotates several times a day, gm msg_21e9c350); the notice goes to the live seat, never to a
    predecessor. `live_sessions` = the tmux sessions that are up (None: not known, the status alone decides)."""
    now = time.time() if now is None else now
    out, seen = [], {_root(author)}

    def add(agent, from_chat):
        r = _root(agent)
        if r and r not in seen:
            seen.add(r)
            out.append((agent, from_chat))
    agent = _chat_agent(chat, metas, live_sessions)
    if agent:
        add(agent, True)
    since = now - window_s
    for session, (agent, meta) in sorted(metas.items()):
        if _root(agent) in seen or not _live(session, meta, live_sessions):
            continue
        try:
            paths = list(find_transcripts(session, agent, meta) or [])
        except Exception:  # noqa: BLE001 — one seat's lookup failing never blocks the others
            paths = []
        if any(transcript_mentions(p, card_id, since) for p in paths):
            add(agent, False)
    return out


def notify(card_id, author, chat, metas, find_transcripts, send, *, name=None, answer=None, written=False,
           note=False, now=None, live_sessions=None):
    """Send each recipient its notice through `send(to_agent, subject, body)`. Returns [(agent, ok)]."""
    sent = []
    for agent, from_chat in recipients(card_id, author, chat, metas, find_transcripts, now=now,
                                       live_sessions=live_sessions):
        text = notice_text(card_id, name=name, answer=answer, written=written, note=note, from_chat=from_chat)
        try:
            send(agent, text, text)
            sent.append((agent, True))
        except Exception:  # noqa: BLE001 — one failed send never stops the next
            sent.append((agent, False))
    return sent
