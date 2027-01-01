"""A one-line nudge draft for an owed row that went overdue (gm msg_d65b9593).

No reminder card: an overdue owed row is only the "they owe you" line on the person's brief (the owner brief when
the row names no one). Prep by default: this drafts the nudge Shaw could send, in his voice, and stores it in the
register's nudge_draft table, where the brief shows it as "draft ready". Nothing here sends it or contacts anyone.

One headless `claude -p` pass per row, promise and quote on stdin (never argv). The subprocess is injected
(`runner`) so tests never reach the CLI. A failed pass stores no text and counts an attempt; the caller retries
on a later sweep, up to MAX_ATTEMPTS."""
import json
import os
import subprocess
import time
from typing import Dict, List, Optional

from postcall import effects, extractor

PROMPT_VERSION = "nudge-v1"
MAX_ATTEMPTS = 3
MAX_CHARS = 200
_PREFIX = ["env", "-u", "TMUX", "-u", "TMUX_PANE", "nice", "-n", "19", "taskset", "-c", "6,7"]
# The child reads an inbound quote (untrusted text from outside the fleet): it gets NO tools, no MCP servers and
# no user/project settings (hooks), whatever binary POSTCALL_CLAUDE_BIN names (gm msg_93204cb4).
NO_TOOLS = ["--tools", "", "--strict-mcp-config", "--setting-sources", "local"]

PROMPT = """You draft ONE short text message that Shaw could send to nudge someone about a promise they made \
to him that is now past its date. You only draft it; nobody sends it unless Shaw does.

Write it as Shaw, in his voice: casual, warm, direct, like a quick text between people who work together. \
One sentence, at most {max_chars} characters. Use their first name if the person is named; if the person is \
"someone ... mentioned" or unknown, use no name. Mention the thing they said they would do in plain words. \
No greeting line, no sign-off, no emoji, no quotes around it, no dates you were not given, no pressure or guilt.

Answer with JSON only: {{"draft": "<the message>"}}

PROMISE:
{doc}
"""


def _doc(row: Dict, ev: List[Dict]) -> str:
    first = ev[0] if ev else {}
    return json.dumps({"person": row.get("person") or "", "promised": row.get("what") or "",
                       "was_due": row.get("by_when") or "", "said_on_call": (first.get("excerpt") or "")[:400]},
                      ensure_ascii=False)


def draft(row: Dict, ev: List[Dict], *, runner=None, claude_bin=None, model=None, timeout=120) -> Optional[str]:
    """The nudge text, or None when the CLI or its output failed."""
    runner = runner or effects._run          # a CLI child keeps the sweep's lock (effects._run)
    argv = _PREFIX + [claude_bin or os.environ.get("POSTCALL_CLAUDE_BIN", "claude"), *NO_TOOLS, "-p"]
    model = model or os.environ.get("POSTCALL_EXTRACT_MODEL")
    if model:
        argv += ["--model", model]
    try:
        proc = runner(argv, capture_output=True, text=True, timeout=timeout, env=effects.headless_env(),
                      input=PROMPT.format(max_chars=MAX_CHARS, doc=_doc(row, ev)))
        if proc.returncode != 0:
            return None
        parsed = extractor.parse_output(proc.stdout)
    except Exception:                        # noqa: BLE001 - one bad row must never wedge the sweep
        return None
    text = parsed.get("draft") if isinstance(parsed, dict) else None
    if not isinstance(text, str):
        return None
    text = " ".join(text.split()).strip().strip('"').strip()
    if not text or len(text) > MAX_CHARS:
        return None
    return text


def _ensure(con) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS nudge_draft (obligation_id TEXT PRIMARY KEY, text TEXT,"
                " source TEXT NOT NULL, prompt_version TEXT, attempts INTEGER NOT NULL DEFAULT 0, at INTEGER NOT NULL)")


def get(acct, reg, oid) -> Optional[Dict]:
    con = acct.connect(reg)
    try:
        with con:
            _ensure(con)
        r = con.execute("SELECT obligation_id, text, source, prompt_version, attempts, at FROM nudge_draft"
                        " WHERE obligation_id=?", (oid,)).fetchone()
        return dict(zip(("obligation_id", "text", "source", "prompt_version", "attempts", "at"), r)) if r else None
    finally:
        con.close()


def ensure_draft(acct, reg, row: Dict, now, *, runner=None) -> Optional[str]:
    """The row's draft: an existing one is kept; else one pass, stored (text or a counted failure). Returns the
    text, or None while there is none (failed, or out of attempts)."""
    have = get(acct, reg, row["id"])
    if have and have["text"]:
        return have["text"]
    if have and have["attempts"] >= MAX_ATTEMPTS:
        return None
    text = draft(row, acct.evidence(row["id"], path=reg), runner=runner)
    con = acct.connect(reg)
    try:
        with con:
            _ensure(con)
            con.execute("INSERT INTO nudge_draft (obligation_id, text, source, prompt_version, attempts, at)"
                        " VALUES (?,?,'postcall',?,1,?) ON CONFLICT(obligation_id) DO UPDATE SET"
                        " text=excluded.text, prompt_version=excluded.prompt_version,"
                        " attempts=nudge_draft.attempts+1, at=excluded.at",
                        (row["id"], text, PROMPT_VERSION, int(now if now is not None else time.time())))
    finally:
        con.close()
    return text
