"""send_approval.py — the approval server's signature on a person's "Send this reply" tap.

A reply result card (filed with `approval.py request --send-payload`) carries the facts of one reply: the channel,
the thread, the message it answers, and the reply text. The card's summary must open with the block
`Reply: <text>` (the whole text, then the end of the summary or a blank line): what the person reads first is exactly what
gets signed, checked when the card is filed and again when it is signed. The recipient (thread, message) is not shown on
the card; the device's helper must refuse a reply_msg_id that is not a message in thread_id. When a person
answers that card with the
option labelled SEND_LABEL, the answer path signs those facts with the server's Ed25519 key and writes the
signed request into a local spool. A separate shipper copies the spool to the device that sends (it verifies the
signature offline with the public key it was built with).

The signed bytes are the nine LF-terminated lines of `orchestraos-send-v1` (the receiving helper rebuilds them from
the request). One signature per card id, never re-issued; nothing is signed for an agent's answer, for any other
option, or for a card without a send payload. Values come from the card row, never from the answering client.

Key: a 32-byte Ed25519 private seed, base64 on one line, mode 0600, read by reference from ORCHESTRA_SEND_KEY_PATH
(default ~/.secrets/approval-send-<key id>.key). It is never logged or printed. Missing key = nothing signed (the card
still records the answer; the send just does not happen). Mode 0600 keeps out other Unix users, not agents running as
the same user: like the person check on the answer path, this guards against mistakes, not a deliberate agent.
Double sends: the shipper delivers at least once; the helper must keep sent card ids for at least the expiry window
(plus clock skew) and refuse a repeat.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import time

SEND_LABEL = "Send this reply"
VERSION_LINE = "orchestraos-send-v1"
KEY_ID = os.environ.get("ORCHESTRA_SEND_KEY_ID", "apr-2026-12")
EXPIRY_S = 900                     # the helper refuses anything later than tap + 15 min
MAX_FIELD = 512
CHANNELS = ("imessage", "whatsapp")
FIELDS = ("obligation_id", "channel", "thread_id", "reply_msg_id")


class SendPayloadError(ValueError):
    pass


def validate_payload(p) -> dict:
    """The send facts a card may carry, checked at card creation. Every field but obligation_id must be present;
    none over MAX_FIELD bytes or holding CR/LF; the text is any non-empty string (it is hashed, not put on a line)."""
    if not isinstance(p, dict):
        raise SendPayloadError("send payload must be a JSON object")
    out = {}
    for k in FIELDS:
        v = p.get(k, "")
        if not isinstance(v, str):
            raise SendPayloadError(f"{k} must be a string")
        if k != "obligation_id" and not v:
            raise SendPayloadError(f"{k} is required")
        if len(v.encode("utf-8")) > MAX_FIELD or "\r" in v or "\n" in v:
            raise SendPayloadError(f"{k} is over {MAX_FIELD} bytes or holds a line break")
        out[k] = v
    if out["channel"] not in CHANNELS:
        raise SendPayloadError(f"channel must be one of {', '.join(CHANNELS)}")
    text = p.get("text")
    if not isinstance(text, str) or not text:
        raise SendPayloadError("text is required")
    out["text"] = text
    return out


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def signed_bytes(key_id: str, card_id: str, p: dict, expires_at: int) -> bytes:
    lines = [VERSION_LINE, f"key_id={key_id}", f"card_id={card_id}", f"obligation_id={p['obligation_id']}",
             f"channel={p['channel']}", f"thread_id={p['thread_id']}", f"reply_msg_id={p['reply_msg_id']}",
             f"text_sha256={text_sha256(p['text'])}", f"expires_at={int(expires_at)}"]
    for ln in lines[1:]:
        if "\r" in ln or "\n" in ln:
            raise SendPayloadError("a signed line holds a line break")
    return ("\n".join(lines) + "\n").encode("utf-8")


def key_path(key_id: str = KEY_ID) -> str:
    return os.environ.get("ORCHESTRA_SEND_KEY_PATH") or os.path.expanduser(f"~/.secrets/approval-send-{key_id}.key")


def load_private_key(path: str):
    """The Ed25519 private key at `path`, or None when it is missing, readable by others, or malformed."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077:
            return None
        with open(path, "rb") as f:
            seed = base64.b64decode(f.read().strip(), validate=True)
        return Ed25519PrivateKey.from_private_bytes(seed) if len(seed) == 32 else None
    except (OSError, ValueError):
        return None


def spool_dir() -> str:
    base = os.environ.get("ORCHESTRA_DIR") or os.path.expanduser("~/.orchestra")
    return os.environ.get("ORCHESTRA_SEND_SPOOL") or os.path.join(base, "state", "send-outbox")


def chosen_label(row: dict) -> str:
    """The label of the option this answered card was answered with ('' when it has none)."""
    try:
        menu = json.loads(row.get("menu") or "null") or {}
        for o in menu.get("options") or []:
            if isinstance(o, dict) and str(o.get("n")) == str(row.get("option_n")):
                return str(o.get("label") or "")
    except (TypeError, ValueError, AttributeError):
        pass
    return ""


def payload_of(row: dict):
    try:
        ev = json.loads(row.get("evidence") or "null")
    except (TypeError, ValueError):
        return None
    return ev.get("send") if isinstance(ev, dict) else None


REPLY_PREFIX = "Reply: "


def text_is_shown(payload: dict, summary) -> bool:
    """True when the card's summary opens with `Reply: <the whole text>`, followed by its end or a blank line: a
    substring elsewhere on the card ("Sam" in the question, half a sentence) is not what the person reads as the reply,
    and a single newline renders as a space in markdown (the rest would read as part of the reply)."""
    t = str((payload or {}).get("text") or "")
    if not t.strip() or not isinstance(summary, str):
        return False
    head = summary.lstrip()
    block = REPLY_PREFIX + t
    return head.startswith(block) and (len(head) == len(block) or head[len(block):].startswith("\n\n"))


def on_answer(row: dict, *, now=None, key=None, spool=None) -> dict | None:
    """Sign and spool the send for an answered card, or do nothing. Returns the request written, or None.
    Signs only: an operator's answer, with the option labelled SEND_LABEL, on a card that carries a valid send
    payload whose text the card shows, and whose card id has no request spooled yet (one signature per card id). Who
    answered is the caller's job (watch_gateway._sign_send_tap runs the person check): `answered_by` alone is
    self-asserted on the CLI edge."""
    if row.get("answered_by") != "operator" or row.get("answer") != "option" or chosen_label(row) != SEND_LABEL:
        return None
    p = payload_of(row)
    if p is None:
        return None
    p = validate_payload(p)
    if not text_is_shown(p, row.get("summary")):
        return None
    card_id = str(row["id"])
    spool = spool or spool_dir()
    final = os.path.join(spool, f"{card_id}.send.json")
    shipped = os.path.join(spool, "shipped", f"{card_id}.send.json")
    if os.path.exists(final) or os.path.exists(shipped):
        return None
    key = key if key is not None else load_private_key(key_path())
    if key is None:
        return None
    now = int(time.time() if now is None else now)
    expires_at = now + EXPIRY_S
    sig = base64.b64encode(key.sign(signed_bytes(KEY_ID, card_id, p, expires_at))).decode("ascii")
    req = {"v": 1, "card_id": card_id, "obligation_id": p["obligation_id"], "mode": "send",
           "reply_to": {"channel": p["channel"], "thread_id": p["thread_id"], "msg_id": p["reply_msg_id"]},
           "text": p["text"], "text_sha256": text_sha256(p["text"]), "requested_at": now,
           "approval": {"key_id": KEY_ID, "sig": sig, "expires_at": expires_at}}
    os.makedirs(spool, mode=0o700, exist_ok=True)
    tmp = os.path.join(spool, f".{card_id}.send.json.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:                       # another answer is writing this card's request right now
        return None
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(req, f, separators=(",", ":"))
        os.link(tmp, final)                       # refuses if this card already has a request: one per card id
    except FileExistsError:
        return None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return req


def approval_record(req: dict) -> dict:
    """What the card shows about its send approval (no text, no key): key id, signature, expiry."""
    return dict(req["approval"])
