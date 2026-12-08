"""mail_midturn.py — urgent mail reaches a WORKING seat at its next tool boundary (Shaw 12-08: "make sure the whole
'sitting in my mailbox' thing actually pings you when mail lands instead of waiting").

The router types mail only into an idle seat, and the Stop hook's [QUEUE-DIGEST] lists it only when the turn ends, so
a seat that worked for 20 minutes saw nothing for 20 minutes. Called from state-event-hook.py on every PostToolUse
(every Claude seat already runs that hook after each tool call), this module looks for pending urgent mail to the
seat and hands it back as the hook's `additionalContext`: one line per message, inside the running turn, never typed
into the composer and never drawn as the operator's message.

  urgent     priority high or critical, or (per seat) a sender in state/midturn-mail.json "urgent_from"
  instant    one indexed query per tool call; the seat's addresses are cached per pane for TARGETS_TTL_S
  traceable  the row turns delivered (delivered_at, metadata.surfaced_by "midturn-hook:<seat>"), and its body is in
             /tmp/agent-msg-<id>.md, the file the router writes
  idempotent claimed with UPDATE ... WHERE status='pending': a row is surfaced once, by this hook or by the router
  robust     any error is no notice (the router and the Stop digest still deliver it); the hook never fails a turn

Lanes with their own delivery are left alone: a person's held message (typed in as his words), card answers, and the
rotation plumbing. Config, all optional: <data dir>/state/midturn-mail.json
  {"enabled": true, "urgent_from": {"<seat>": ["<sender>", ...]}}
"""
import json
import os
import sqlite3
import tempfile
import time

# subprocess and importlib are imported only on a seat-cache miss: this runs after EVERY tool call of every seat, and
# those two imports alone cost ~20 ms (measured 12-08); the cached path is a file read and one indexed query.

URGENT = ("high", "critical")
#: Types another lane delivers (or that must never surface mid-turn).
SKIP_TYPES = ("held_message", "approval_resolved", "questionnaire_submitted", "promote_notice",
              "lineage_hydrate", "lineage_soft_handoff")
MAX_NOTICES = 5
TARGETS_TTL_S = 30
SUBJECT_MAX = 80


def _now_iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1e6) % 1000000:06d}+00:00"


def load_config(orch):
    try:
        with open(os.path.join(orch, "state", "midturn-mail.json")) as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError):
        return {}


def _resolver():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "agent_queue_drain_for_midturn", os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent-queue-drain.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.resolve_canonical


def _tmux_session(pane):
    import subprocess
    r = subprocess.run(["tmux", "display-message", "-p", "-t", pane, "#S"], capture_output=True, text=True, timeout=2)
    return r.stdout.strip() if r.returncode == 0 else ""


def seat_targets(orch, pane, events_dir, now, session_of=_tmux_session):
    """(seat, [every to_agent this seat answers to]) or None. Cached per pane for TARGETS_TTL_S and while the registry
    is unchanged, so most tool calls read one small file instead of asking tmux and parsing the registry. A pane that
    is no seat (tmux knows no session for it) is cached too, as seat None."""
    reg = os.path.join(orch, "registry.json")
    try:
        reg_mtime = os.stat(reg).st_mtime
    except OSError:
        reg_mtime = None
    cache = os.path.join(events_dir, f"mail-{pane.lstrip('%')}.json")
    try:
        with open(cache) as f:
            c = json.load(f)
        if 0 <= now - c["at"] < TARGETS_TTL_S and c.get("reg_mtime") == reg_mtime:
            return (c["seat"], c["targets"]) if c.get("seat") and c.get("targets") else None
    except (OSError, ValueError, KeyError, TypeError):
        pass
    session = session_of(pane)
    if not session:
        _write_cache(cache, events_dir, {"at": now, "reg_mtime": reg_mtime, "seat": None, "targets": []})
        return None
    seat, targets = session, {session}
    try:
        with open(reg) as f:
            resolved = _resolver()(session, json.load(f))
        if resolved:
            seat = resolved[0]
            targets |= {resolved[0]} | set(resolved[1])
    except Exception:  # noqa: BLE001 — no registry: the session name alone
        pass
    out = sorted(targets)
    _write_cache(cache, events_dir, {"at": now, "reg_mtime": reg_mtime, "seat": seat, "targets": out})
    return seat, out


def _write_cache(cache, events_dir, rec):
    try:
        os.makedirs(events_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=events_dir, suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(rec, f)
        os.replace(tmp, cache)
    except OSError:
        pass


def pending_urgent(db, targets, urgent_from):
    """Pending urgent rows to `targets`, oldest first, at most MAX_NOTICES. Uses idx_messages_inbox."""
    ph = ",".join("?" * len(targets))
    skip = ",".join("?" * len(SKIP_TYPES))
    senders = list(urgent_from or [])
    by_sender = f" OR from_agent IN ({','.join('?' * len(senders))})" if senders else ""
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
    try:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute(
            f"SELECT id, from_agent, to_agent, type, priority, subject, body, created_at, metadata FROM messages "
            f"WHERE to_agent IN ({ph}) AND status = 'pending' AND type NOT IN ({skip}) "
            f"AND (priority IN ('high', 'critical'){by_sender}) ORDER BY created_at LIMIT {MAX_NOTICES}",
            list(targets) + list(SKIP_TYPES) + senders)]
    finally:
        c.close()


def write_message_file(row, tmp_dir="/tmp"):
    """The body file the router writes (message-router.py format_injection), 0600, never through a symlink."""
    path = os.path.join(tmp_dir, f"agent-msg-{row['id']}.md")
    text = (f"# Message {row['id']}\n"
            f"From: {row['from_agent']}\nType: {row['type']}\nPriority: {row['priority']}\n"
            f"Sent: {row['created_at']}\nSubject: {row.get('subject') or '(none)'}\n"
            f"If this message is marked [FINAL]: do NOT reply unless it explicitly asks a question.\n\n"
            f"{row.get('body') or ''}\n")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    return path


def claim(db, row, seat, now):
    """Turn the row delivered iff it is still pending. True when this call won it (the router or another hook did not)."""
    try:
        md = json.loads(row.get("metadata") or "{}")
        md = md if isinstance(md, dict) else {}
    except (ValueError, TypeError):
        md = {}
    md.update({"surfaced_by": f"midturn-hook:{seat}", "midturn_surfaced_at": _now_iso(now)})
    c = sqlite3.connect(db, timeout=2)
    try:
        cur = c.execute("UPDATE messages SET status = 'delivered', delivered_at = ?, metadata = ? "
                        "WHERE id = ? AND status = 'pending'", [_now_iso(now), json.dumps(md), row["id"]])
        c.commit()
        return cur.rowcount == 1
    finally:
        c.close()


def notice_line(row, path):
    subject = " ".join(str(row.get("subject") or "(no subject)").split())[:SUBJECT_MAX]
    return f"[MAIL from {row['from_agent']} | {row['priority']}] {subject} - read {path}"


def run(orch, pane, *, events_dir=None, db=None, tmp_dir="/tmp", now=None, session_of=_tmux_session):
    """The additionalContext text for this tool boundary, or None. Never raises."""
    try:
        if not pane:
            return None
        cfg = load_config(orch)
        if cfg.get("enabled") is False:
            return None
        t = time.time() if now is None else now
        events_dir = events_dir or os.path.join(orch, "state", "agent-events", "panes")
        seat = seat_targets(orch, pane, events_dir, t, session_of=session_of)
        if not seat:
            return None
        canon, targets = seat
        db = db or os.path.join(orch, "state", "tasks.db")
        urgent_from = ((cfg.get("urgent_from") or {}).get(canon) or []) if isinstance(cfg.get("urgent_from"), dict) else []
        lines = []
        for row in pending_urgent(db, targets, urgent_from):
            path = write_message_file(row, tmp_dir)
            if claim(db, row, canon, t):
                lines.append(notice_line(row, path))
        if not lines:
            return None
        return ("Mail arrived while you were working (already marked delivered; read each file, act on it, "
                "ack with msg_store.py ack --message-id <id>):\n" + "\n".join(lines))
    except Exception:  # noqa: BLE001 — no notice; the router and the Stop digest still deliver it
        return None
