#!/usr/bin/env python3
"""send_time_delivery.py: type a fresh message into an IDLE seat right after it is sent.

Before this, a message waited for a router pass, and a pass delivers one message at a time (about
6 s each), so the last seat in a burst of 13 waited more than a minute. msg_store.send now starts
this script, detached, for each critical/high/medium message on the installed bus
(msg_store.deliver_at_send). It makes ONE attempt through the router's own gates and the shared
pane lock, and gives up at the first doubt: anything it does not deliver stays pending for the
router exactly as before.

    - Delivered only to an idle seat: no person typing in it, past its cooldown and (for medium) its breathe
      window as the router applies them, agent_is_idle, and nothing older or more urgent pending for the
      same addressee (the router's order: priority, then age).
    - Left to the router: low priority, held rows, a forwarded address (a rotation), headless,
      service and digest seats, and recipients with a lane charter.
    - Once only: store.claim() is a compare-and-set on the pending row, the same lock the router
      takes, so the router and this script can never both type one message.
    - Off switch: SEND_TIME_DELIVERY=off, or a file named send-time-delivery.disabled in the store's
      state directory.

Usage: send_time_delivery.py <msg_id>   (prints router-style log lines; msg_store sends them to the
router log)."""
from __future__ import annotations

import importlib.util
import os
from datetime import datetime, timezone
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
INLINE_PRIORITIES = ("critical", "high", "medium")
DISABLED_FILE = "send-time-delivery.disabled"

# Every router name attempt() reads; a test checks they all exist in message-router.py.
ROUTER_NAMES = (
    "INFRA", "COOLDOWN_SECONDS", "live_sessions", "load_agent_meta", "resolve_delivery_target",
    "agent_for_session", "is_service_target", "routing_runtime", "headless_seat_for",
    "is_digest_session", "load_charter", "_is_held_row", "client_presence", "attached_presence_hold",
    "agent_is_idle", "injection_text", "inject", "load_cooldowns", "save_cooldowns", "log", "telegram",
    "session_info", "BREATHE_WINDOW_S", "_breathe_exempt", "load_env_telegram",
)

_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def queued_behind(store, msg) -> bool:
    """True when another pending row for the same addressee is more urgent, or as urgent and older: the router
    delivers those first (priority, then age), and so must this path, or "do X" then "cancel X" lands reversed."""
    rank = _RANK.get(msg.get("priority"), 3)
    with store._conn() as conn:
        rows = conn.execute("SELECT priority, created_at FROM messages WHERE to_agent=? AND status='pending' AND id<>?",
                            (msg["to_agent"], msg["id"])).fetchall()
    for pri, created in rows:
        r = _RANK.get(pri, 3)
        if r < rank or (r == rank and (created or "") <= (msg.get("created_at") or "")):
            return True
    return False


def disabled(db_path) -> bool:
    if (os.environ.get("SEND_TIME_DELIVERY") or "").strip().lower() in ("0", "off", "false", "no"):
        return True
    return (Path(str(db_path)).parent / DISABLED_FILE).exists()


def load_router():
    spec = importlib.util.spec_from_file_location("message_router_send_time", HERE / "message-router.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def attempt(msg_id: str, *, store=None, router=None, now: float | None = None) -> str:
    """One delivery attempt for one message. Returns 'delivered', 'stuck', 'failed', 'held:<why>'
    (the seat is not ready; the router keeps the row) or 'skipped:<why>' (not ours to deliver)."""
    if store is None:
        from msg_store import MessageStore
        store = MessageStore()
    if disabled(store.db_path):
        return "skipped:disabled"
    mr = router if router is not None else load_router()
    now = time.time() if now is None else now

    msg = store.get(msg_id)
    if not msg or msg.get("status") != "pending":
        return "skipped:not-pending"
    if msg.get("priority") not in INLINE_PRIORITIES:
        return "skipped:priority"
    if not (msg.get("subject") or "").strip() and not (msg.get("body") or "").strip():
        return "skipped:empty"            # the router marks these delivered silently
    if mr._is_held_row(msg):
        return "skipped:held-row"         # queued for a turn boundary, the router's call
    agent = msg["to_agent"]
    if mr.load_charter(agent):
        return "skipped:charter"

    sessions = mr.live_sessions()
    meta = mr.load_agent_meta()
    session, forwarded_from, _reason = mr.resolve_delivery_target(agent, sessions, meta)
    if session is None or forwarded_from is not None or session in mr.INFRA or session not in sessions:
        return "skipped:target"
    seat_agent = mr.agent_for_session(session, meta) or agent
    if mr.is_service_target(seat_agent):
        return "skipped:service"
    runtime = mr.routing_runtime(seat_agent, meta)
    if mr.headless_seat_for(session, runtime):
        return "skipped:headless"
    if mr.is_digest_session(session):
        return "skipped:digest"

    if queued_behind(store, msg):
        return "skipped:queued-behind"
    if now - mr.load_cooldowns().get(session, 0) < mr.COOLDOWN_SECONDS:
        return "held:cooldown"
    if msg.get("priority") != "critical" and mr.attached_presence_hold(mr.client_presence(), session, now):
        return "held:attached-active"
    # The breathe window, exactly as the router applies it: a seat active in the last BREATHE_WINDOW_S may be talking
    # to a person from the phone or watch (no tmux client to see); only critical, high and held rows skip it.
    _attached, idle_secs = mr.session_info().get(session, (0, 1e9))
    if idle_secs < mr.BREATHE_WINDOW_S and not mr._breathe_exempt(msg):
        return "held:breathe-window"
    if not mr.agent_is_idle(session, runtime):
        return "held:not-idle"

    if not store.claim(msg_id):
        return "skipped:raced"
    result = mr.inject(session, mr.injection_text(msg, store), runtime, msg_id=msg_id)
    if result in ("submitted", "stuck"):
        store.deliver(msg_id)
        try:
            store.stamp_metadata(msg_id, delivery_path="send-time")
        except Exception:  # noqa: BLE001 — the log line is the record
            pass
        mr.save_cooldowns({session: now})  # merged into the file under its lock (newest stamp per seat wins)
        if result == "stuck":
            with store._conn() as conn:
                conn.execute("UPDATE messages SET error=? WHERE id=?",
                             ("send-time: Enter swallowed — text left in input line, alerted the operator",
                              msg_id))
            mr.log(f"SEND-TIME STUCK {msg_id} -> {agent}: Enter swallowed, text left in input line")
            mr.load_env_telegram()        # the router loads it once per pass; this process never ran one
            mr.telegram(f"⚠️ Router: message to {agent} is sitting UNSUBMITTED in its input line "
                        f"(Enter swallowed). Press Enter in that session or clear it. "
                        f"Msg: {(msg.get('subject') or msg_id)[:60]}")
            return "stuck"
        mr.log(f"SEND-TIME DELIVERED {msg_id} -> {agent} ({session})")
        return "delivered"
    if result in ("held", "cleared"):
        # Nothing was typed (another sender held the pane, or our own text was cleared): the row goes
        # back to pending with its retry budget intact.
        store.defer(msg_id, error=f"send-time: {result}; left for the router")
        mr.log(f"SEND-TIME {result.upper()} {msg_id} -> {agent}: row back to pending for the router")
        return "held:pane"
    # The paste never landed: the router's own outcome for this (one retry spent, dead-letter at max).
    store.fail(msg_id, error="send-time: paste never landed")
    mr.log(f"SEND-TIME FAILED inject {msg_id} -> {agent}: left for the router's retry")
    return "failed"


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: send_time_delivery.py <msg_id>", file=sys.stderr)
        return 2
    try:
        outcome = attempt(argv[0])
    except Exception as e:  # noqa: BLE001 — the router is the recovery path
        print(f"{datetime.now(timezone.utc).isoformat()} [send-time] error on {argv[0]}: {e!r}", flush=True)
        return 1
    if not outcome.startswith("skipped:") and outcome not in ("delivered", "stuck"):
        print(f"{datetime.now(timezone.utc).isoformat()} [send-time] {argv[0]}: {outcome}", flush=True)
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(HERE.parent))
    sys.path.insert(0, str(HERE))
    sys.exit(main())
