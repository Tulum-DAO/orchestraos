#!/usr/bin/env python3
"""card_reply_guard — Stop hook: a reply that talks about a card names the card's full id (card chip, 2026-12-31).

The chat turns a full card id (apr_<8 hex>_<digits>, or qnr_...) into an answerable chip, so the operator can
answer the card right there. A reply that says "it's on your card" with no id gives nothing to tap, and a
short id (apr_7d6f3e4c) never renders a chip at all. At Stop this hook reads the turn's final reply and blocks
the stop ONCE when:
  - it carries a short id: the reason lists the full id of each one it can resolve; or
  - a sentence refers to a card (an approval/decision card, "the card", "your card", the Approvals page, "tap
    Approve", "on your phone") and the reply names no full id, while the seat has cards waiting: the reason
    lists them (newest first, at most 5) and the `approval.py pending --grep` lookup for another seat's card.
Never blocked: quiet and acknowledge turns (last line ⤷ quiet / ⤷ continuing), turns opened by seat or machine
mail, sentences about the future ("it will come back on a card"), code fences, quoted lines, other kinds of
card (SD, credit, payment, UI cards). When the seat declines a block (it meant no
card, it answers the block with `⤷ quiet` alone), the guard stays quiet for that session for SNOOZE_S. The block
never asks for the reply again: it has already rendered, so a re-send would show it twice.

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
                   "[QUEUE-DIGEST]", "[WAL DELTA]", "[PROMOTE]", "[LINEAGE INIT]")
ACK_CONTINUE = "continue"     # what the acknowledge marker's hook injects, exactly

FULL_ID = re.compile(r"\b(?:apr|qnr)_[0-9a-f]{8}_\d{1,8}\b")
SHORT_ID = re.compile(r"\b((?:apr|qnr)_[0-9a-f]{8})\b(?!_\d)")
FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
CARD_REF = re.compile(
    r"\b(?:approval|decision|go/no-go|outage|pending|answerable)\s+cards?\b"
    r"|\b(?:the|this|that|your|its|my)\s+card\b(?!'s\s+(?:border|radius|padding|margin|layout|styles?|edge|height|width|colou?r|shadow|spacing|font))"
    r"|\bcards?(?:'s|\s+is)?\s+(?:waiting|pending|on\s+your)\b"
    r"|\bApprovals\s+(?:page|tab|screen|surface)\b"
    r"|\btap\s+(?:Approve|Deny|Done|Yes|No|Can't)\b",
    re.I)
OTHER_CARD = re.compile(
    r"\b(?:sd|micro\s*sd|memory|credit|debit|payment|gift|sim|business|index|tarot|playing|graphics|video|sound|"
    r"report|score|id|key|wild|red|yellow|flash|smart|network|capture)\s+cards?\b"
    r"|\bcards?\s+(?:edge|layout|grid|component|heights?|styles?|stack|deck|reader|slot)\b"
    r"|\b(?:ToolCard|CardChip|card\s+chip|card\s+component|cards?\s+on\s+the\s+account)\b"
    # the Now tray's own words for cards as a count or a feature, not one decision (gm msg_d69b9a96; the tripwire's
    # false positives): "Cards waiting (120)", "the card tray", "the card rule", "cards went from 138 to 126",
    # "the person card" / "a person row"
    r"|\bcards?\s+waiting\s*\(?\s*\d+"
    r"|\bcards?[\s-]+(?:tray|rule|links?|fold|feed|list|count|row|chip)s?\b"
    r"|\bcards?\s+(?:went|go|goes|dropped|drops|rose|rises|fell|falls)\s+(?:(?:down|up)\s+)?(?:from|to)\s+\d"
    r"|\bperson\s+(?:cards?|rows?)\b",
    re.I)
# A reply about another kind of card altogether (a memory card being copied, a payment card) or about building the
# card UI: no sentence in it is about a decision waiting on the operator, whatever its wording.
OFF_TOPIC = re.compile(r"\b(?:SSD|mounted|unmounted|erased?|disk\s+utility|Time\s+Machine|billing\s+account|"
                       r"payment\s+(?:profile|method|setup)|card\s+number|expir(?:y|ed)\s+card)\b", re.I)
# A SENTENCE about building the card UI (its look, not a decision): file types, units, layout words.
UI_WORK = re.compile(r"\b(?:\w+\.(?:tsx|jsx|css|swift)|\d+\s?px|border|radius|padding|wraps\s+at|kanban|board)\b", re.I)
# What the blocked seat does next. Its reply has ALREADY rendered in the chat: re-sending the text shows it twice
# (Shaw caught it, gm msg_d69b9a96). So: one short line with the id, or the quiet marker, never the reply again.
NEXT_STEP = ("Your reply is already on screen: NEVER re-send its text (a re-send shows it twice). If it is about a "
             "card, send ONE short line naming the full apr_ id (e.g. \"That's apr_1a2b3c4d_11112222.\"). If you meant "
             "no card, reply with `⤷ quiet` alone.")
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
        if CARD_REF.search(s) and not OTHER_CARD.search(s) and not UI_WORK.search(s) and not FUTURE.search(s):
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


def seat_names(seat, env=None):
    """Every author name this seat's cards can carry: the tmux session, the registry agent it resolves to (key or
    tmux_session, then succeeded_by), every predecessor whose chain ends there, and their lineage_roots, each with
    -g<N>/-gen<N> collapsed. A malformed registry falls back to the session name alone."""
    names = {_canon(seat)} if seat else set()
    try:
        with open(os.path.join(_data_dir(env), "registry.json")) as fh:
            agents = (json.load(fh) or {}).get("agents") or {}
        if not isinstance(agents, dict):
            return names
        agents = {k: r for k, r in agents.items() if isinstance(r, dict)}

        def nxt(k):
            n = agents[k].get("succeeded_by")
            return n if isinstance(n, str) and n in agents else None

        def chain(k):
            out = [k]
            while len(out) < 20 and nxt(out[-1]) and nxt(out[-1]) not in out:
                out.append(nxt(out[-1]))
            return out

        start = seat if seat in agents else next(
            (k for k, r in agents.items() if r.get("tmux_session") == seat), None)
        if start is None:
            return names
        mine = set(chain(start))
        end = chain(start)[-1]
        mine.update(k for k in agents if chain(k)[-1] == end)      # predecessors under another name
        for k in mine:
            names.update(_canon(n) for n in (k, agents[k].get("lineage_root")) if isinstance(n, str) and n)
    except (OSError, ValueError, AttributeError, TypeError):
        return {_canon(seat)} if seat else set()
    names.discard("")
    return names


def _tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def pending_cards(conn, names):
    """(id, title) of the seat's waiting cards and questionnaires, newest first, at most MAX_LISTED."""
    rows = list(conn.execute("SELECT id, from_agent, question, created_at FROM approval_requests "
                             "WHERE status='pending' ORDER BY created_at DESC LIMIT 500"))
    if "questionnaires" in _tables(conn):
        rows += list(conn.execute("SELECT id, from_agent, title, created_at FROM questionnaires "
                                  "WHERE status='pending' ORDER BY created_at DESC LIMIT 200"))
    rows.sort(key=lambda r: str(r[3] or ""), reverse=True)
    return [(r[0], _title(r[2])) for r in rows if _canon(r[1]) in names][:MAX_LISTED]


def resolve_short(conn, short):
    """Full ids that start with this short id (any status), newest first."""
    table, title = (("questionnaires", "title") if short.startswith("qnr_") else ("approval_requests", "question"))
    if table not in _tables(conn):
        return []
    rows = conn.execute(f"SELECT id, {title}, status FROM {table} WHERE substr(id, 1, ?) = ? "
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
        opener, read = None, False
        if not isinstance(text, str):
            opener, text = _read_turn(payload.get("transcript_path") or "")
            read = True
        if payload.get("stop_hook_active"):
            # The reply that answers a Stop-hook block. It answers THIS guard's block (blocked_at is recent) and still
            # names no full id: the seat meant no card, stay quiet for the session. Either way the block is settled.
            if (state.get("blocked_at") and t - state["blocked_at"] < 600 and (text or "").strip()
                    and not FULL_ID.search(text)):
                _write_state(state_path, {"snoozed_until": t + SNOOZE_S})
            elif state.get("blocked_at"):
                _write_state(state_path, {k: v for k, v in state.items() if k != "blocked_at"})
            return None
        if state.get("blocked_at"):         # an ordinary turn: any earlier block is settled
            state = {k: v for k, v in state.items() if k != "blocked_at"}
            _write_state(state_path, state)
        if not text or not text.strip():
            return None
        if state.get("snoozed_until", 0) > t:
            return None
        if text.lstrip().startswith(("{", "[{")):     # a machine reply (JSON for a headless caller), not prose
            return None
        lines = [l.strip() for l in text.strip().splitlines() if l.strip()]
        if lines and lines[-1] in QUIET_MARKERS:
            return None
        shorts = short_ids(text)
        mentions = refers_to_a_card(text) and not FULL_ID.search(text)
        if not shorts and not mentions:
            return None
        if not read:            # only now: the transcript is read when the reply might be refused
            opener, _ = _read_turn(payload.get("transcript_path") or "")
        if isinstance(opener, str) and (opener.lstrip().startswith(MACHINE_OPENERS)
                                        or opener.strip() == ACK_CONTINUE):
            return None
        conn = _connect(env)
        if conn is None:
            return None
        try:
            parts = []
            if shorts:
                found = []
                for sh in shorts:
                    for fid, title, status in resolve_short(conn, sh):
                        found.append(f"  {fid} ({status}) {title}")
                if found:
                    parts.append("Your reply names a card by its SHORT id, which renders no chip. Use the full id:\n"
                                 + "\n".join(found))
            if mentions:
                mine = pending_cards(conn, seat_names(_seat(env), env))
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
                "reason": "[CARD-ID] " + "\n\n".join(parts) + "\n" + NEXT_STEP}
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
