#!/usr/bin/env python3
"""How fast mail goes round between a set of seats: mail -> ring -> read -> reply, per direction.

For every message from one seat in the set to another (A -> B):
  ring   first doorbell ring for B that names the message id (from a ring log, JSONL {"ts", "agent", "ids"}), minus
         the message's created_at. Absent when no ring log is given or no ring named it.
  read   B's ack (acknowledged_at) minus created_at. Reading a mailbox stamps nothing, so the ack is the read.
  reply  B's answer to A minus created_at: the first B -> A message whose parent_id is this message, else the first
         B -> A message after it (within --reply-window hours) when B answered with a fresh send.
Each direction gets count, p50 and p95 per step, in seconds. Read-only: the database is opened with mode=ro.

  python3 scripts/mail_loop_latency.py --seats friday,grok-bot,runday --since 2026-12-05
  python3 scripts/mail_loop_latency.py --seats friday,runday --ring-log <doorbell ring log> --json
A ring log comes from a doorbell that writes one; without one, ring shows as absent.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


def default_db() -> Path:
    base = os.environ.get("ORCHESTRA_DIR") or os.environ.get("ORCH_DIR") or str(Path.home() / ".orchestra")
    return Path(base) / "state" / "tasks.db"


def ts(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def pct(xs: list[float], p: float) -> float | None:
    """Nearest-rank percentile; None for no data."""
    if not xs:
        return None
    s = sorted(xs)
    k = max(0, min(len(s) - 1, math.ceil(p / 100 * len(s)) - 1))
    return s[k]


def load_rings(path: str | None) -> dict[tuple[str, str], datetime]:
    """(agent, message id) -> first ring time."""
    out: dict[tuple[str, str], datetime] = {}
    if not path:
        return out
    try:
        lines = Path(path).expanduser().read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        t, agent = ts(ev.get("ts")), ev.get("agent")
        if not t or not isinstance(agent, str):
            continue
        for mid in ev.get("ids") or []:
            if isinstance(mid, str) and ((agent, mid) not in out or t < out[(agent, mid)]):
                out[(agent, mid)] = t
    return out


def measure(db: Path, seats: list[str], since: str | None = None, ring_log: str | None = None,
            reply_window_h: float = 24.0) -> dict:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    marks = ",".join("?" * len(seats))
    q = (f"SELECT id, from_agent, to_agent, parent_id, created_at, acknowledged_at FROM messages "
         f"WHERE from_agent IN ({marks}) AND to_agent IN ({marks}) AND from_agent != to_agent")
    args: list = [*seats, *seats]
    if since:
        q += " AND created_at >= ?"
        args.append(since)
    rows = [dict(r) for r in con.execute(q + " ORDER BY created_at", args)]
    con.close()
    rings = load_rings(ring_log)
    # The first threaded answer per (message, who answered, to whom): a follow-up by the sender or a third seat's
    # reply in the same thread is never taken for B's answer to A.
    by_parent: dict[tuple[str, str, str], dict] = {}
    for r in rows:
        k = (r["parent_id"], r["from_agent"], r["to_agent"])
        if r["parent_id"] and k not in by_parent:
            by_parent[k] = r
    window = timedelta(hours=reply_window_h)
    dirs: dict[str, dict[str, list[float]]] = {}
    for i, m in enumerate(rows):
        t0 = ts(m["created_at"])
        if not t0:
            continue
        d = dirs.setdefault(f"{m['from_agent']} -> {m['to_agent']}", {"ring": [], "read": [], "reply": [], "n": []})
        d["n"].append(1)
        rung = rings.get((m["to_agent"], m["id"]))
        if rung:
            d["ring"].append((rung - t0).total_seconds())
        acked = ts(m["acknowledged_at"])
        if acked:
            d["read"].append((acked - t0).total_seconds())
        ans = by_parent.get((m["id"], m["to_agent"], m["from_agent"]))
        if not ans:
            # A fresh send only: a threaded answer to another message is that message's reply, not this one's.
            ans = next((r for r in rows[i + 1:] if r["from_agent"] == m["to_agent"] and r["to_agent"] == m["from_agent"]
                        and r["parent_id"] in (None, "", m["id"])), None)
            if ans and (ts(ans["created_at"]) or t0) - t0 > window:
                ans = None
        if ans and ts(ans["created_at"]):
            d["reply"].append((ts(ans["created_at"]) - t0).total_seconds())
    out = {}
    for k, d in sorted(dirs.items()):
        out[k] = {"messages": len(d["n"])}
        for step in ("ring", "read", "reply"):
            xs = d[step]
            out[k][step] = {"count": len(xs), "p50_s": pct(xs, 50), "p95_s": pct(xs, 95)}
    return out


def fmt(s: float | None) -> str:
    if s is None:
        return "-"
    if s < 120:
        return f"{s:.0f}s"
    if s < 7200:
        return f"{s / 60:.1f}m"
    return f"{s / 3600:.1f}h"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--seats", required=True, help="comma-separated seat ids")
    ap.add_argument("--since", help="ISO date/time (UTC) to start from")
    ap.add_argument("--db", default=str(default_db()))
    ap.add_argument("--ring-log", help="JSONL of doorbell rings: {ts, agent, ids}")
    ap.add_argument("--reply-window", type=float, default=24.0, help="hours a fresh send still counts as the reply")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    seats = [s.strip() for s in a.seats.split(",") if s.strip()]
    if len(seats) < 2:
        ap.error("--seats needs at least two seats")
    res = measure(Path(a.db), seats, a.since, a.ring_log, a.reply_window)
    if a.json:
        print(json.dumps(res, indent=2))
        return 0
    for k, v in res.items():
        steps = "  ".join(f"{s} n={v[s]['count']} p50={fmt(v[s]['p50_s'])} p95={fmt(v[s]['p95_s'])}" for s in ("ring", "read", "reply"))
        print(f"{k:28} msgs={v['messages']:<4} {steps}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
