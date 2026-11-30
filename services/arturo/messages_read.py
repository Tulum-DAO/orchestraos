"""Shaw's received messages (iMessage + WhatsApp), READ-ONLY, for Arturo's answers: "what did X text me", "any messages
from clients today", "give me my daily update" (gm msg_df321b3e).

CONSENT: Shaw allowed Arturo (OpenAI) to read message summaries on card apr_684bc4b0, answered 2026-11-28 19:2x Tulum.
Scope: names + summaries or <=20-word excerpts, only what the answer needs; read-only; nothing is ever sent for him.

The store is intake-dev's (contract msg_e95e481d): one sqlite file, opened `mode=ro` + `PRAGMA query_only=1`, never
through its writer (open_store creates and chmods), never copied. Tables read: items (id, source, thread, sender,
from_me, ts, text, summary, due, meta), classification (item_id, klass: an OPEN label string; "personal" is out of
work views) and daily_digest (date, payload: intake-dev's precomputed JSON for that day). A message body never leaves
this module whole: the gist is intake-dev's summary, else the first EXCERPT_WORDS words.
"""
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

STORE_ENV = "ARTURO_MESSAGES_STORE"
DEFAULT_STORE = os.path.expanduser("~/seats/intake-dev/intake-dev/state/secure/intake-store.db")
EXCERPT_WORDS = 20
MAX_ROWS = 25
PERSONAL = "personal"
NOT_WORK = (PERSONAL, "automated")   # never read out in the daily update
DIGEST_SAY_MAX = 10                   # work items named aloud; the rest are counted
ITEM_COLS = ("id", "source", "thread", "sender", "from_me", "ts", "text", "summary", "due", "meta")


class StoreUnavailable(Exception):
    pass


def store_path():
    return os.environ.get(STORE_ENV) or DEFAULT_STORE


def _connect(path=None):
    path = path or store_path()
    if not os.path.exists(path):
        raise StoreUnavailable("the message store is not there")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=1")
    return conn


def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (name,)).fetchone()


def gist(summary, text):
    """intake-dev's summary when it has one, else the first EXCERPT_WORDS words of the body (never the whole body)."""
    s = (summary or "").strip()
    if s:
        return s
    words = (text or "").split()
    return " ".join(words[:EXCERPT_WORDS]) + (" ..." if len(words) > EXCERPT_WORDS else "")


def _row(r, klass=None):
    out = {"id": r["id"], "source": r["source"], "thread": r["thread"] or "", "sender": r["sender"] or "",
           "from_me": bool(r["from_me"]), "ts": r["ts"], "gist": gist(r["summary"], r["text"])}
    if r["due"]:
        out["due"] = r["due"]
    if klass:
        out["klass"] = klass
    return out


def _query(where, args, limit, path=None, work_only=False):
    with closing(_connect(path)) as conn:
        joined = _has_table(conn, "classification")
        sel = ", ".join(f"i.{c}" for c in ITEM_COLS)
        if joined:
            sql = f"SELECT {sel}, c.klass FROM items i LEFT JOIN classification c ON c.item_id = i.id"
        else:
            sql = f"SELECT {sel}, NULL AS klass FROM items i"
        if work_only and joined:
            where = where + ["(c.klass IS NULL OR c.klass != ?)"]
            args = list(args) + [PERSONAL]
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY i.ts DESC LIMIT ?"
        rows = conn.execute(sql, list(args) + [max(1, min(int(limit), MAX_ROWS))]).fetchall()
    return [_row(r, r["klass"]) for r in rows]


def _like(val):
    """A substring pattern with LIKE's own % and _ taken literally (ESCAPE '\\')."""
    v = str(val).lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{v}%"


def search(sender=None, thread=None, text=None, since=None, until=None, limit=10, path=None):
    """Messages Shaw RECEIVED matching every given filter (case-insensitive substrings; since/until = epoch seconds),
    newest first."""
    where, args = ["(i.from_me IS NULL OR i.from_me = 0)"], []
    for col, val in (("sender", sender), ("thread", thread), ("text", text)):
        if val:
            where.append(f"lower(coalesce(i.{col}, '')) LIKE ? ESCAPE '\\'")
            args.append(_like(val))
    if since is not None:
        where.append("i.ts >= ?")
        args.append(int(since))
    if until is not None:
        where.append("i.ts < ?")
        args.append(int(until))
    return _query(where, args, limit, path)


def thread(thread_name, n=10, path=None):
    """The last n lines of one thread, both sides (from_me says which were Shaw's), newest first."""
    if not thread_name:
        return []
    return _query(["lower(coalesce(i.thread, '')) LIKE ? ESCAPE '\\'"], [_like(thread_name)], n, path)


def recent(hours=24, path=None, now=None):
    """What Shaw received in the last `hours` (max 168), personal items left out, newest first."""
    now = time.time() if now is None else now
    hours = max(1, min(float(hours or 24), 168))
    return _query(["(i.from_me IS NULL OR i.from_me = 0)", "i.ts >= ?"], [int(now - hours * 3600)], MAX_ROWS, path,
                  work_only=True)


def resolve_date(date=None, tz="America/Cancun", now=None):
    """'today' / 'yesterday' / YYYY-MM-DD / None (today) in Shaw's zone."""
    today = datetime.fromtimestamp(time.time() if now is None else now, ZoneInfo(tz)).date()
    d = (date or "today").strip().lower()
    if d == "today":
        return today.isoformat()
    if d == "yesterday":
        return (today - timedelta(days=1)).isoformat()
    return datetime.strptime(d, "%Y-%m-%d").date().isoformat()


def daily_digest(date=None, path=None, now=None):
    """intake-dev's precomputed digest for that day (a dict), or None when it has not written one."""
    day = resolve_date(date, now=now)
    with closing(_connect(path)) as conn:
        if not _has_table(conn, "daily_digest"):
            return None
        r = conn.execute("SELECT payload FROM daily_digest WHERE date = ?", (day,)).fetchone()
    if r is None:
        return None
    try:
        return json.loads(r["payload"])
    except (TypeError, ValueError):
        return None


# ---- speech-sized answers (what Arturo's tools return) -----------------------------------------------------------
def _when(ts, tz="America/Cancun"):
    try:
        return datetime.fromtimestamp(int(ts), ZoneInfo(tz)).strftime("%a %H:%M")
    except (TypeError, ValueError, OSError):
        return "?"


def say_rows(rows, empty):
    if not rows:
        return empty
    lines = []
    for r in rows:
        who = "you" if r["from_me"] else (r["sender"] or r["thread"] or "someone")
        where = f" in {r['thread']}" if r["thread"] and r["thread"] != r["sender"] else ""
        tag = f" [{r['klass']}]" if r.get("klass") else ""
        lines.append(f"- {_when(r['ts'])} {who}{where}{tag}: {r['gist']}")
    return "\n".join(lines)


def say_digest(payload, day):
    if not payload:
        return f"No daily update has been prepared for {day} yet."
    c = payload.get("counts") or {}
    head = (f"Daily update for {payload.get('date', day)}: {c.get('work_items', 0)} work items, "
            f"{c.get('done', 0)} done, {c.get('waiting', 0)} waiting.")
    lines = [head]
    work = [it for it in payload.get("items") or [] if isinstance(it, dict) and it.get("klass") not in NOT_WORK]
    for it in work[:DIGEST_SAY_MAX]:
        due = f" (due {it['due']})" if it.get("due") else ""
        lines.append(f"- {it.get('status', '?')}: {it.get('sender') or it.get('thread') or 'someone'}"
                     f" [{it.get('klass') or '?'}]: {it.get('summary') or ''}{due}")
    if len(work) > DIGEST_SAY_MAX:
        lines.append(f"...and {len(work) - DIGEST_SAY_MAX} more work items.")
    return "\n".join(lines)
