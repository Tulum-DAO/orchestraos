#!/usr/bin/env python3
"""card_reply_guard — Stop hook: a reply that talks about a card names the card's full id (card chip, 2026-12-31).

The chat turns a full card id (apr_<8 hex>_<digits>, or qnr_...) into an answerable chip, so the operator can
answer the card right there. A reply that says "it's on your card" with no id gives him nothing to tap, and a
short id (apr_7d6f3e4c) never renders a chip at all. At Stop this hook reads the turn's final reply and blocks
the stop ONCE when:
  - it carries a short id: the reason lists the full id of each one it can resolve; or
  - a sentence refers to a card (an approval/decision card, "the card", "your card", the Approvals page, "tap
    Approve", "on your phone") and the reply names no full id, while the seat has cards waiting: the reason
    lists them (newest first, at most 5) and the `approval.py pending --grep` lookup for another seat's card.
Never blocked: quiet and acknowledge turns (last line ⤷ quiet / ⤷ continuing), turns opened by seat or machine
mail, sentences about the future ("it will come back on a card"), code fences, quoted lines, other kinds of
card (SD, credit, payment, UI cards). When the seat sends the same kind of reply again after a block (it meant no
card), the guard stays quiet for that session for SNOOZE_S.

Read-only on the approvals store. Fail-open on any error. All paths env-overridable (CRG_*) for hermetic tests.
"""
import json
import os
import re
import sqlite3
import sys
import time


def _default_data_dir():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.append(root)
    from orchestra_cli.settings import data_dir
    return str(data_dir())


MAX_LISTED = 5
SNOOZE_S = 1800
QUIET_MARKERS = ("⤷ quiet", "⤷ continuing")
# Turns a seat or a daemon opened: mail, task notices, hook feedback. Their replies are bookkeeping, not answers.
MACHINE_OPENERS = ("[MSG from", "<task-notification", "[SYSTEM NOTIFICATION", "Stop hook feedback",
                   "[QUEUE-DIGEST]", "[WAL DELTA]", "[PROMOTE]", "[LINEAGE INIT]", "continue")

FULL_ID = re.compile(r"\b(?:apr|qnr)_[0-9a-f]{8}_\d{1,8}\b")
SHORT_ID = re.compile(r"\b((?:apr|qnr)_[0-9a-f]{8})\b(?!_\d)")
FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
CARD_REF = re.compile(
    r"\b(?:approval|decision|go/no-go|outage|pending|answerable)\s+cards?\b"
    r"|\b(?:the|this|that|your|a|one|its|my|his|their)\s+card\b"
    r"|\bcards?\s+(?:is\s+)?(?:waiting|pending|on\s+your)\b"
    r"|\bApprovals\s+(?:page|tab|screen|surface)\b"
    r"|\btap\s+(?:Approve|Deny|Done|Yes|No|Can't)\b",
    re.I)
OTHER_CARD = re.compile(
    r"\b(?:sd|micro\s*sd|memory|credit|debit|payment|gift|sim|business|index|tarot|playing|graphics|video|sound|"
    r"report|score|id|key|wild|red|yellow|flash|smart|network|capture)\s+cards?\b"
    r"|\bcards?\s+(?:edge|layout|grid|component|heights?|styles?|stack|deck|reader|slot)\b"
    r"|\b(?:ToolCard|CardChip|card\s+chip|card\s+component|cards?\s+on\s+the\s+account)\b",
    re.I)
# A reply about another kind of card altogether (a memory card being copied, a payment card): no sentence in it
# is about an approval card, whatever its wording (tuned on the 12-28..12-31 replies: an SD-card rescue thread).
OFF_TOPIC = re.compile(r"\b(?:SSD|mounted|unmounted|erased?|disk\s+utility|Time\s+Machine|billing\s+account|"
                       r"payment\s+(?:profile|method|setup)|card\s+number|expir(?:y|ed)\s+card)\b", re.I)
FUTURE = re.compile(r"\b(?:will|won't|'ll|going\s+to|once\s+it|when\s+it'?s\s+(?:done|ready)|comes?\s+back)\b", re.I)


def _data_dir(env):
    return (env or {}).get("ORCHESTRA_DIR") or os.environ.get("ORCHESTRA_DIR") or _default_data_dir()


def _env(env, key, default=None):
    return (env or {}).get(key) or os.environ.get(key) or default


def _text_of(msg):
    c = (msg or {}).get("content")
    if isinstance(c, str):
        return c
    return "\n".join(b.get("text", "") for b in (c or []) if isinstance(b, dict) and b.get("type") == "text")


def _read_turn(transcript_path):
    """(opening user prompt, final assistant text) of the last main-chain turn, read from the transcript tail."""
    opener, last = None, None
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 4_000_000))
            lines = fh.read().decode("utf-8", "ignore").splitlines()
    except OSError:
        return None, None
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("isSidechain"):
            continue
        m = d.get("message") or {}
        if d.get("type") == "user" and m.get("role") == "user" and isinstance(m.get("content"), str):
            opener, last = m["content"], None
        elif d.get("type") == "assistant":
            t = _text_of(m)
            if t.strip():
                last = t
    return opener, last


def _prose(text):
    """The reply without code fences and quoted lines: what is said in the agent's own words."""
    text = FENCE.sub(" ", text or "")
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith(">"))


def refers_to_a_card(text):
    """True when a sentence of the reply's prose refers to an approval card in the present (not a future one)."""
    prose = _prose(text)
    if OFF_TOPIC.search(prose):
        return False
    for s in SENTENCE.split(prose):
        if CARD_REF.search(s) and not OTHER_CARD.search(s) and not FUTURE.search(s):
            return True
    return False


def short_ids(text):
    """Short card ids (no _<digits> tail) the reply names without also naming their full id."""
    full = {f.rsplit("_", 1)[0] for f in FULL_ID.findall(text or "")}
    return sorted({s for s in SHORT_ID.findall(text or "") if s not in full})


def _canon(agent):
    return re.sub(r"-(?:gen|g)\d+$", "", str(agent or ""))


def _seat(env):
    seat = _env(env, "CRG_SEAT")
    if seat:
        return seat
    if os.environ.get("TMUX") and os.environ.get("TMUX_PANE"):
        import subprocess
        return subprocess.run(["tmux", "display-message", "-p", "-t", os.environ["TMUX_PANE"], "#S"],
                              capture_output=True, text=True, timeout=2).stdout.strip()
    return ""


def _connect(env):
    db = _env(env, "CRG_DB") or os.path.join(_data_dir(env), "state", "tasks.db")
    if not os.path.exists(db):
        return None
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)


def _title(q):
    return " ".join(str(q or "").split())[:100]


def pending_cards(conn, seat):
    """(id, title) of the seat's waiting cards, newest first, at most MAX_LISTED. The seat matches its own
    generations (gm, gm-g12, gm-gen12 are one author)."""
    rows = conn.execute("SELECT id, from_agent, question FROM approval_requests WHERE status='pending' "
                        "ORDER BY created_at DESC LIMIT 500").fetchall()
    me = _canon(seat)
    return [(r[0], _title(r[2])) for r in rows if _canon(r[1]) == me][:MAX_LISTED]


def resolve_short(conn, short):
    """Full ids that start with this short id (any status), newest first."""
    rows = conn.execute("SELECT id, question, status FROM approval_requests WHERE substr(id, 1, ?) = ? "
                        "ORDER BY created_at DESC LIMIT 3", (len(short) + 1, short + "_")).fetchall()
    return [(r[0], _title(r[1]), r[2]) for r in rows]


def _snooze_path(env, sid):
    sid = "".join(c for c in str(sid or "nosession") if c.isalnum() or c in "-_")[:80] or "nosession"
    return os.path.join(_env(env, "CRG_STATE_DIR") or os.path.join(_data_dir(env), "state", "card-guard"),
                        f"{sid}.json")


def _read_state(path):
    try:
        with open(path) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(path, d):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(d, fh)


def run(payload, env=None, now=None):
    """Core, hermetic-testable. Returns {"decision": "block", "reason": ...} or None (= let the stop through)."""
    try:
        payload = payload or {}
        t = time.time() if now is None else now
        state_path = _snooze_path(env, payload.get("session_id"))
        state = _read_state(state_path)
        text = payload.get("last_assistant_message")
        opener, tail_text = _read_turn(payload.get("transcript_path") or "")
        if not isinstance(text, str):
            text = tail_text
        if not text or not text.strip():
            return None
        if text.lstrip().startswith(("{", "[{")):     # a machine reply (JSON for a headless caller), not prose
            return None
        lines = [l.strip() for l in text.strip().splitlines() if l.strip()]
        if lines and lines[-1] in QUIET_MARKERS:
            return None
        if isinstance(opener, str) and opener.lstrip().startswith(MACHINE_OPENERS):
            return None
        if payload.get("stop_hook_active"):
            # The reply that answers this guard's own block. Still no id: the seat meant no card. Stay quiet.
            if state.get("blocked_at") and t - state["blocked_at"] < 600 and not FULL_ID.search(text):
                _write_state(state_path, {"snoozed_until": t + SNOOZE_S})
            return None
        if state.get("snoozed_until", 0) > t:
            return None
        shorts = short_ids(text)
        mentions = refers_to_a_card(text) and not FULL_ID.search(text)
        if not shorts and not mentions:
            return None
        conn = _connect(env)
        if conn is None:
            return None
        try:
            parts = []
            if shorts:
                found = []
                for s in shorts:
                    for fid, title, status in resolve_short(conn, s):
                        found.append(f"  {fid} ({status}) {title}")
                if found:
                    parts.append("Your reply names a card by its SHORT id, which renders no chip. Use the full id:\n"
                                 + "\n".join(found))
            if mentions:
                mine = pending_cards(conn, _seat(env))
                if mine:
                    parts.append(
                        "Name the card: your reply refers to a card but carries no card id, so there is nothing to "
                        "answer in the chat. Your waiting cards, newest first:\n"
                        + "\n".join(f"  {cid} {title}" for cid, title in mine)
                        + "\nIf it is another seat's card or a topic, look it up: "
                          "python3 scripts/approval.py pending --grep <topic>")
        finally:
            conn.close()
        if not parts:
            return None
        _write_state(state_path, {"blocked_at": t})
        return {"decision": "block",
                "reason": "[CARD-ID] " + "\n\n".join(parts)
                          + "\nRe-send the reply with the full apr_ id. If you meant no card, re-send it unchanged."}
    except Exception:  # noqa: BLE001 -- a reply guard must never wedge a session
        return None


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:  # noqa: BLE001
        return 0
    out = run(payload)
    if out:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
