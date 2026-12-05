"""Is one of the owner's pipelines running right now? One sentence each, READ-ONLY, in well under two seconds:
"are we still running intake on WhatsApp?", "is iMessage intake working?", "did the post-call sweep run?", "is the
calendar fresh?".

What it reads (paths from a config file, ARTURO_STATUS_CONFIG, default <ORCHESTRA_DIR>/state/arturo-status.json; nothing
about one install is built in):
  {"mac_host": "<tailscale host name or IP of the machine the messages come from>",
   "pull_logs": {"whatsapp": "<log>", "imessage": "<log>"},   # last line: an ISO time + "rc=N", else the file's mtime;
                                                                # "ingest-lag <source> Ns" anywhere in it is the lag
   "postcall_log": "<log>",                                     # last line: JSON {"errors": [...], "failed_effects": [...]}
   "calendar_dir": "<dir>",                                     # newest file = last refresh
   "expect_every_s": {"whatsapp": 3600, ...}}                   # a run older than twice this looks stalled
plus the message-intake store (messages_read: newest row and rows in the last 3 hours per source) and `tailscale status
--json` for the Mac. A source that is not configured says "I can't tell", never a guess.
"""
import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime, timezone

from services.arturo import messages_read as mr

CONFIG_ENV = "ARTURO_STATUS_CONFIG"
SOURCES = {"whatsapp": "WhatsApp", "imessage": "iMessage"}
WHAT = ("whatsapp", "imessage", "postcall", "calendar")
DEFAULT_EVERY_S = {"whatsapp": 3600, "imessage": 900, "postcall": 300, "calendar": 3600}
RECENT_S = 3 * 3600
TAILSCALE_TIMEOUT_S = 1.5
STORE_TIMEOUT_S = 0.3         # a locked store answers "unknown" for that source fast (its own reader waits 5 s)
STORE_QUERY_S = 0.3           # ...and so does a query that runs long (codex r2): SQLite is interrupted past it


def _str(cfg, key):
    v = cfg.get(key)
    return v if isinstance(v, str) and v else None


def _dict(cfg, key):
    v = cfg.get(key)
    return v if isinstance(v, dict) else {}


def _every(cfg, what):
    v = _dict(cfg, "expect_every_s").get(what)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else DEFAULT_EVERY_S[what]


def load_config(path=None):
    base = os.environ.get("ORCHESTRA_DIR") or os.path.expanduser("~/.orchestra")
    path = path or os.environ.get(CONFIG_ENV) or os.path.join(base, "state", "arturo-status.json")
    try:
        with open(path) as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _tailscale_json():
    try:
        r = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True,
                           timeout=TAILSCALE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _mac(cfg, tailscale):
    host = _str(cfg, "mac_host")
    if not host:
        return None
    try:
        peers = (json.loads(tailscale() or "{}") or {}).get("Peer") or {}
    except Exception:  # noqa: BLE001 — a hung or broken tailscale is "unknown", never a held answer
        return None
    for p in peers.values():
        if isinstance(p, dict) and (p.get("HostName") == host or host in (p.get("TailscaleIPs") or [])):
            online = p.get("Online")
            return online if isinstance(online, bool) else None    # no state reported: unknown, never "offline"
    return None


def _say_mac(online):
    return {True: "Mac online", False: "Mac offline"}.get(online, "Mac status unknown")


def _at(ts, tz):
    return datetime.fromtimestamp(ts, tz).strftime("%-I:%M %p")


def _ago(age):
    return f"{round(age / 3600)} h ago" if age >= 5400 else f"{max(1, round(age / 60))} min ago"


def _tail(path):
    """(the last non-empty lines of the file's tail, its mtime); (None, None) when it can't be read."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8192))
            lines = [l for l in f.read().decode("utf-8", "replace").splitlines() if l.strip()]
        return lines, os.path.getmtime(path)
    except OSError:
        return None, None


def _last_line(path):
    lines, mtime = _tail(path)
    return (None, None) if lines is None else ((lines[-1] if lines else ""), mtime)


def _pull(path, source):
    """(ts, rc, lag_s) of the last pull logged at path; ts None when there is no log."""
    lines, mtime = _tail(path) if path else (None, None)
    if lines is None:
        return None, None, None
    line = lines[-1] if lines else ""
    m = re.match(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z", line)
    try:
        ts = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() if m else mtime
    except ValueError:                               # a garbled time: the file's own time instead
        ts = mtime
    rc = re.search(r"\brc=(\d+)", line)
    lag = next((m for m in (re.search(rf"ingest-lag\b[^|]*?\b{source} (\d+)s", l) for l in reversed(lines)) if m),
               None)                                 # the newest line that reports a lag, not only the last line
    return ts, (int(rc.group(1)) if rc else None), (int(lag.group(1)) if lag else None)


def _store_counts(source, store, now):
    """(newest ts, rows in the last RECENT_S) for a source; (None, None) when the store can't be read fast."""
    path = store or mr.store_path()
    if not os.path.exists(path):
        return None, None
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=STORE_TIMEOUT_S)) as conn:
            conn.execute("PRAGMA query_only=1")
            deadline = time.monotonic() + STORE_QUERY_S
            conn.set_progress_handler(lambda: time.monotonic() > deadline, 1000)   # non-zero = interrupt
            r = conn.execute("SELECT max(ts), sum(ts >= ?) FROM items WHERE source = ?",
                             (now - RECENT_S, source)).fetchone()
        return r[0], int(r[1] or 0)
    except sqlite3.Error:
        return None, None


def _intake(source, cfg, store, tz, now, tailscale):
    name = f"{SOURCES[source]} intake"
    every = _every(cfg, source)
    log_path = _dict(cfg, "pull_logs").get(source)
    ts, rc, lag = _pull(log_path if isinstance(log_path, str) else None, source)
    newest, recent = _store_counts(source, store, now)
    if ts is None and newest is None:
        return f"I can't tell whether {name} is running: I have no pull log or store for it."
    facts = []
    if ts is not None:
        facts.append(f"last pull {_at(ts, tz)}" + (f", {_ago(now - ts)}" if now - ts > 2 * every else "")
                     + (" (ok)" if rc == 0 else f" failed (rc {rc})" if rc else ""))
    if newest:
        facts.append(f"newest message {_at(newest, tz)}, {recent} in the last 3 hours")
    if lag is not None:
        facts.append(f"lag {round(lag / 60)} min")
    facts.append(_say_mac(_mac(cfg, tailscale)))
    running = ts is not None and now - ts <= 2 * every and rc in (None, 0)
    return f"{name} {'is running' if running else 'looks stalled'}: " + "; ".join(facts) + "."


def _postcall(cfg, tz, now):
    line, mtime = _last_line(_str(cfg, "postcall_log")) if _str(cfg, "postcall_log") else (None, None)
    if line is None:
        return "I can't tell whether the post-call sweep is running: I have no log for it."
    every = _every(cfg, "postcall")
    try:
        run = json.loads(line)
    except ValueError:
        run = {}
    errors = len(run.get("errors") or []) if isinstance(run, dict) else 0
    failing = len(run.get("failed_effects") or []) if isinstance(run, dict) else 0
    running = now - mtime <= 2 * every
    when = f"last run {_at(mtime, tz)}" + ("" if running else f", {_ago(now - mtime)}")
    tail = f", {errors} error{'s' if errors != 1 else ''}" + (
        f", {failing} effect{'s' if failing != 1 else ''} failing" if failing else "")
    return f"The post-call sweep {'is running' if running else 'looks stalled'}: {when}{tail}."


def _calendar(cfg, tz, now):
    d = _str(cfg, "calendar_dir")                    # a path, never an int (os.scandir would take it as an fd)
    try:
        newest = max((e.stat().st_mtime for e in os.scandir(d) if e.is_file()), default=None) if d else None
    except OSError:
        newest = None
    if newest is None:
        return "I can't tell whether the calendar is fresh: I have no calendar folder for it."
    every = _every(cfg, "calendar")
    fresh = now - newest <= 2 * every
    return (f"The calendar is {'fresh' if fresh else 'stale'}: last refreshed {_at(newest, tz)}"
            + ("" if fresh else f", {_ago(now - newest)}") + ".")


def status(what="all", cfg=None, store=None, tz=None, now=None, tailscale=None):
    """One sentence per pipeline asked about ('whatsapp', 'imessage', 'postcall', 'calendar' or 'all')."""
    cfg = load_config() if cfg is None else cfg
    cfg = cfg if isinstance(cfg, dict) else {}
    now = time.time() if now is None else now
    tailscale = tailscale or _tailscale_json
    mac = {}

    def ts_once():                                   # one tailscale call per answer, whatever is asked
        if "v" not in mac:
            try:
                mac["v"] = tailscale()
            except Exception:  # noqa: BLE001
                mac["v"] = None
        return mac["v"]
    picks = WHAT if what in (None, "", "all") else [w for w in WHAT if w == what] or WHAT
    out = []
    names = {"postcall": "the post-call sweep", "calendar": "the calendar refresh"}
    for w in picks:
        try:
            if w in SOURCES:
                out.append(_intake(w, cfg, store, tz, now, ts_once))
            elif w == "postcall":
                out.append(_postcall(cfg, tz, now))
            else:
                out.append(_calendar(cfg, tz, now))
        except Exception:  # noqa: BLE001 — one unreadable pipeline never costs the others their answer
            out.append(f"I can't tell whether {names.get(w, SOURCES.get(w, w) + ' intake')} is running: "
                       f"its status could not be read.")
    return "\n".join(out)
