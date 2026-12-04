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
    host = cfg.get("mac_host")
    if not host:
        return None
    try:
        peers = (json.loads(tailscale() or "{}") or {}).get("Peer") or {}
    except Exception:  # noqa: BLE001 — a hung or broken tailscale is "unknown", never a held answer
        return None
    for p in peers.values():
        if isinstance(p, dict) and (p.get("HostName") == host or host in (p.get("TailscaleIPs") or [])):
            return bool(p.get("Online"))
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
    ts = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() if m else mtime
    rc = re.search(r"\brc=(\d+)", line)
    lag = next((m for m in (re.search(rf"ingest-lag\b[^|]*?\b{source} (\d+)s", l) for l in reversed(lines)) if m),
               None)                                 # the newest line that reports a lag, not only the last line
    return ts, (int(rc.group(1)) if rc else None), (int(lag.group(1)) if lag else None)


def _store_counts(source, store, now):
    try:
        with closing(mr._connect(store)) as conn:
            r = conn.execute("SELECT max(ts) AS newest, sum(ts >= ?) AS recent FROM items WHERE source = ?",
                             (now - RECENT_S, source)).fetchone()
        return r["newest"], int(r["recent"] or 0)
    except (mr.StoreUnavailable, Exception):  # noqa: BLE001 — a status answer never breaks on the store
        return None, None


def _intake(source, cfg, store, tz, now, tailscale):
    name = f"{SOURCES[source]} intake"
    every = (cfg.get("expect_every_s") or {}).get(source, DEFAULT_EVERY_S[source])
    ts, rc, lag = _pull((cfg.get("pull_logs") or {}).get(source), source)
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
    line, mtime = _last_line(cfg.get("postcall_log")) if cfg.get("postcall_log") else (None, None)
    if line is None:
        return "I can't tell whether the post-call sweep is running: I have no log for it."
    every = (cfg.get("expect_every_s") or {}).get("postcall", DEFAULT_EVERY_S["postcall"])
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
    d = cfg.get("calendar_dir")
    try:
        newest = max((e.stat().st_mtime for e in os.scandir(d) if e.is_file()), default=None) if d else None
    except OSError:
        newest = None
    if newest is None:
        return "I can't tell whether the calendar is fresh: I have no calendar folder for it."
    every = (cfg.get("expect_every_s") or {}).get("calendar", DEFAULT_EVERY_S["calendar"])
    fresh = now - newest <= 2 * every
    return (f"The calendar is {'fresh' if fresh else 'stale'}: last refreshed {_at(newest, tz)}"
            + ("" if fresh else f", {_ago(now - newest)}") + ".")


def status(what="all", cfg=None, store=None, tz=None, now=None, tailscale=None):
    """One sentence per pipeline asked about ('whatsapp', 'imessage', 'postcall', 'calendar' or 'all')."""
    cfg = load_config() if cfg is None else cfg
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
    for w in picks:
        if w in SOURCES:
            out.append(_intake(w, cfg, store, tz, now, ts_once))
        elif w == "postcall":
            out.append(_postcall(cfg, tz, now))
        else:
            out.append(_calendar(cfg, tz, now))
    return "\n".join(out)
