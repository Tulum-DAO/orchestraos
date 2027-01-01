"""Daily ledger of live-partials Scribe spend, across every relay call.

ptt_stream.PartialsEngine caps ONE conversation at its budget (300 s). This counts the Scribe-seconds billed by all
of them per UTC day in one small JSON file, and the first time a day passes the limit (ARTURO_PARTIALS_DAILY_ALARM_S,
default 3000) it mails ONE line to ARTURO_PARTIALS_ALARM_TO (a fleet seat, by the message store). Unset recipient =
counted, nobody mailed. Nothing here may raise into the audio path: every failure is swallowed, and the alarm goes
out on its own thread.
"""
import fcntl
import json
import os
import queue
import sys
import threading
import time
from pathlib import Path

LEDGER_ENV = "ARTURO_PARTIALS_LEDGER"            # default <ORCHESTRA_DIR>/state/arturo/partials-scribe.json
LIMIT_ENV = "ARTURO_PARTIALS_DAILY_ALARM_S"
ALARM_TO_ENV = "ARTURO_PARTIALS_ALARM_TO"
DEFAULT_LIMIT_S = 3000.0


def path():
    env = os.environ.get(LEDGER_ENV)
    if env:
        return Path(env)
    data = os.environ.get("ORCHESTRA_DIR") or str(Path.home() / ".orchestra")
    return Path(data) / "state" / "arturo" / "partials-scribe.json"


def limit_s():
    try:
        v = float(os.environ.get(LIMIT_ENV) or DEFAULT_LIMIT_S)
    except ValueError:
        return DEFAULT_LIMIT_S
    return v if v > 0 and v != float("inf") else DEFAULT_LIMIT_S


def _alarm(to, line):
    root = str(Path(__file__).resolve().parents[2])           # msg_store.py is code in the checkout
    if root not in sys.path:
        sys.path.insert(0, root)
    from msg_store import MessageStore
    MessageStore().send(from_agent="arturo", to_agent=to, type="status", priority="medium",
                        subject="ARTURO PARTIALS SPEND: live-transcript Scribe seconds over the daily limit", body=line)


def _send(alarm, to, line):
    try:
        alarm(to, line)
    except Exception:  # noqa: BLE001 — a lost alarm must never touch the call
        pass


_FROM_ENV = object()


def add(seconds, now=time.time, alarm=_alarm, background=True, ledger=None, to=_FROM_ENV, limit=None):
    """Add `seconds` to today's total; returns the new total (or `seconds` alone when the file can't be used).
    ledger/to/limit default to the environment NOW; submit() passes the values it read when the audio path billed."""
    try:
        p = Path(ledger) if ledger is not None else path()
        p.parent.mkdir(parents=True, exist_ok=True)
        limit = limit if limit is not None else limit_s()
        with open(str(p) + ".lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            today = time.strftime("%Y-%m-%d", time.gmtime(now()))    # under the lock: days only move forward
            try:
                row = json.loads(p.read_text())
                if not isinstance(row, dict) or not isinstance(row.get("date"), str):
                    raise ValueError
            except (OSError, ValueError):
                row = {"date": today, "seconds": 0.0, "alarmed": False}
            if row["date"] > today:
                return float(seconds)    # another process already counts a later day: never roll it back
            if row["date"] != today:
                row = {"date": today, "seconds": 0.0, "alarmed": False}
            row["seconds"] = round(float(row.get("seconds") or 0.0) + float(seconds), 3)
            cross = row["seconds"] > limit and not row.get("alarmed")
            if cross:
                row["alarmed"] = True
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(row))
            os.replace(tmp, p)
        total = row["seconds"]
    except Exception:  # noqa: BLE001 — counting is best-effort; partials go on
        return float(seconds)
    if to is _FROM_ENV:
        to = os.environ.get(ALARM_TO_ENV)
    if cross and to:
        line = (f"Live partial transcripts billed {total:.0f} Scribe seconds on {today} (UTC), over the daily limit of "
                f"{limit:.0f} s. Each call is capped at its own budget, so this is many calls or a cap that stopped "
                f"working. Ledger: {p}. Turn partials off with ARTURO_STREAM_PARTIALS=0 on the relay.")
        if background:
            threading.Thread(target=_send, args=(alarm, to, line), daemon=True, name="partials-alarm").start()
        else:
            _send(alarm, to, line)
    return total


_QUEUE = queue.SimpleQueue()
_WORKER = None
_WORKER_LOCK = threading.Lock()


def _drain():
    while True:
        seconds, ledger, to, limit = _QUEUE.get()
        add(seconds, ledger=ledger, to=to, limit=limit)


def submit(seconds):
    """The audio path's entry: hand the seconds to one counting thread and return at once (no file, no lock wait)."""
    global _WORKER
    try:
        if _WORKER is None:
            with _WORKER_LOCK:
                if _WORKER is None:
                    _WORKER = threading.Thread(target=_drain, daemon=True, name="partials-ledger")
                    _WORKER.start()
        # Where to count and whom to tell are read HERE, when the audio path billed, never later by the worker.
        _QUEUE.put_nowait((float(seconds), path(), os.environ.get(ALARM_TO_ENV), limit_s()))
    except Exception:  # noqa: BLE001 — counting is best-effort
        pass
