#!/usr/bin/env python3
"""card_reply_guard — Stop hook, LOG ONLY: what the old card guard would have flagged (card guard v2, 2027-01-01).

History. v1 (2026-12-31) BLOCKED a reply that talked about a card with no full id (apr_<8 hex>_<digits> / qnr_...)
until the seat re-sent it naming the card, because only a full id renders the answerable chip. v2 replaces the block:
the API decides once which waiting card an operator-facing reply is ABOUT and attaches that card to the reply's
`cards` (transcript.v2; api/src/services/card-attach.ts decides at the seat's Stop, api/src/lib/turnCards.ts
stampCards reads the decision as its second source). A short id in the text already draws the chip (web, iOS).

This hook NEVER blocks and never prints. For one week (until 2027-01-08) it keeps a log of the replies v1 would have
flagged, so the attach decider can be judged against them: one JSON line per flagged reply to
<data>/logs/card-reply-guard.jsonl (CRG_LOG overrides) with the session, time, seat, the sentence that referred to a
card, the short ids, and whether v1 would have blocked (it needed a waiting card of the seat, or a resolvable short id).
Then remove it from the Stop hooks; scripts/card_reply_tripwire.py keeps the daily count and the weekly attach precision.

What counts as flagged (unchanged from v1, and shared with the tripwire, which imports these functions):
  - the reply carries a short id with no full id beside it; or
  - a sentence refers to a card (an approval/decision card, "the card", "your card", the Approvals page, "tap
    Approve", "on your phone") and the reply names no full id.
Never flagged: quiet and acknowledge turns (last line ⤷ quiet / ⤷ continuing), turns opened by seat or machine mail,
sentences about the future ("it will come back on a card"), code fences, quoted lines, other kinds of card (SD, credit,
payment, UI cards), JSON replies for a headless caller.

Read-only on the approvals store. Fail-open on any error: exit 0, nothing printed. All paths env-overridable (CRG_*)
for hermetic tests.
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


def _log_path(env):
    return _env(env, "CRG_LOG") or os.path.join(_data_dir(env), "logs", "card-reply-guard.jsonl")


LOG_KEEP_S = 7 * 86400   # the log holds reply sentences: rows older than 7 days are dropped (gm condition (c))
LOG_PRUNE_SLACK_S = 86400   # ...once the oldest row is a day past that: about one rewrite a day (review r1 M2)


def _prune_log(path, now, keep_s=LOG_KEEP_S, slack_s=LOG_PRUNE_SLACK_S):
    """Drop rows older than keep_s, only when the OLDEST row is older than keep_s + slack_s (one line read per call
    otherwise, so the rewrite, and its small race with another seat's append, happens about once a day). A row whose
    ts cannot be read is dropped with the old ones. Atomic: tmp + rename."""
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - keep_s))
    trigger = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - keep_s - slack_s))
    try:
        with open(path) as fh:
            first = fh.readline()
        if not first or str(json.loads(first).get("ts") or "") >= trigger:
            return
    except (OSError, ValueError, AttributeError):
        pass
    try:
        with open(path) as fh:
            keep = []
            for line in fh:
                try:
                    if str(json.loads(line).get("ts") or "") >= cutoff:
                        keep.append(line)
                except (ValueError, AttributeError):
                    continue
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w") as fh:
            fh.writelines(keep)
        os.replace(tmp, path)
    except OSError:
        pass


def flagged_sentence(text):
    """The first sentence of the reply's prose that refers to a card (what the tripwire and the log show)."""
    return next((s.strip() for s in SENTENCE.split(_prose(text))
                 if CARD_REF.search(s) and not OTHER_CARD.search(s) and not UI_WORK.search(s) and not FUTURE.search(s)),
                "")


def _would_block(env, shorts, mentions):
    """Whether v1 would have blocked: a short id it could resolve, or a card reference while the seat has cards
    waiting. (ids it would have listed)"""
    conn = _connect(env)
    if conn is None:
        return False, []
    try:
        ids = []
        for sh in shorts:
            ids += [fid for fid, _t, _s in resolve_short(conn, sh)]
        if mentions:
            ids += [cid for cid, _t in pending_cards(conn, seat_names(_seat(env), env))]
        return bool(ids), ids
    finally:
        conn.close()


def run(payload, env=None, now=None):
    """Core, hermetic-testable. ALWAYS returns None: the stop goes through. A reply v1 would have flagged gets one line
    in the log (see the module docstring); nothing else happens."""
    try:
        payload = payload or {}
        if payload.get("stop_hook_active"):        # another hook's block being answered: not a reply to the operator
            return None
        t = time.time() if now is None else now
        text = payload.get("last_assistant_message")
        opener, read = None, False
        if not isinstance(text, str):
            opener, text = _read_turn(payload.get("transcript_path") or "")
            read = True
        if not text or not text.strip():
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
        if not read:            # only now: the transcript is read when the reply is one v1 would have flagged
            opener, _ = _read_turn(payload.get("transcript_path") or "")
        if isinstance(opener, str) and (opener.lstrip().startswith(MACHINE_OPENERS)
                                        or opener.strip() == ACK_CONTINUE):
            return None
        would, ids = _would_block(env, shorts, mentions)
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)),
               "session": str(payload.get("session_id") or "")[:80], "seat": _seat(env),
               "sentence": " ".join(flagged_sentence(text).split())[:240], "short_ids": shorts,
               "would_block": would, "listed": ids[:MAX_LISTED * 2]}
        path = _log_path(env)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _prune_log(path, t)
        with open(path, "a") as fh:
            fh.write(json.dumps(row) + "\n")
        return None
    except Exception:  # noqa: BLE001 -- a reply logger must never wedge a session
        return None


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:  # noqa: BLE001
        return 0
    run(payload)            # logs at most; never prints, never blocks
    return 0


if __name__ == "__main__":
    sys.exit(main())
