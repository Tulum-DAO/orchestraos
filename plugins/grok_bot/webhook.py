#!/usr/bin/env python3
"""POST once when the Grok Bot's mailbox has new pending mail. No LLM, no timer wakes, no ack.

    python3 plugins/grok_bot/webhook.py [--agent grok-bot] [--agent runday] [--alarm-to gm]

`orchestra up` runs this only when [plugins.grok_bot] enabled = true. It watches msg_store
(tasks.db) and, when the agent has pending message ids it has not reported yet, POSTs

    {"agent": "<agent>", "pending": <count>, "new_ids": [<message ids>]}

to the webhook URL your bot app gives you, with "Authorization: Bearer <key>". The payload never
carries a subject or a body: a leaked URL learns only that mail is waiting. The bot reads and
answers the mail itself.

Credentials: <data dir>/state/grok-bot-webhook.env (mode 600, created with REPLACE_ME
placeholders, never overwritten). While either value is still REPLACE_ME, the URL is not https, or
the file is readable by anyone but you, the process stays up and posts nothing. The key is never
logged, and a redirect is never followed. Delivery is at least once: an id is reported again if the
process dies between the POST and recording it, or if it becomes pending again later.
State (ids already posted): <data dir>/state/grok-bot-webhook.json.
Off: [plugins.grok_bot] enabled = false, or touch <data dir>/state/GROK_BOT_WEBHOOK_DISABLED.

Several seats, one process: pass --agent once per seat ([plugins.grok_bot] agents = ["grok-bot", "runday"]).
Each seat has its own <agent>-webhook.env and <agent>-webhook.json, so each bot app has its own URL and key.
Every POST carries ring_id (and an Idempotency-Key header): the same id set always gets the same ring_id, so
a bot that sees it twice can drop the repeat. A seat whose POST keeps failing is re-tried with a growing wait
(retry-s doubling to 60 s). Each accepted ring is one JSON line in <data dir>/logs/doorbell-rings.jsonl
({ts, agent, ids}, millisecond times; scripts/mail_loop_latency.py --ring-log reads it). With --alarm-to, the
seat named there gets one message (ids only) when a seat's POST has failed 3 passes in a row, and one per
message that is still unread 5 minutes after it was rung.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for _p in (ROOT, os.path.join(ROOT, "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from grok_mail_watch import (  # noqa: E402
    DB_NAMES,
    IN_CLOSE_WRITE,
    IN_CREATE,
    IN_MODIFY,
    IN_MOVED_TO,
    Inotify,
    pending_ids,
    read_tenants,
    unread_other_tenants,
)

PLACEHOLDER = "REPLACE_ME"
ENV_TEMPLATE = (
    "# The webhook URL and key your bot app gives you. Placeholders = nothing is posted.\n"
    "GROKBOT_WEBHOOK_URL=REPLACE_ME\n"
    "GROKBOT_WEBHOOK_KEY=REPLACE_ME\n"
)


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} [grok-bot-webhook] {msg}",
          flush=True)


def data_dir() -> str:
    if os.environ.get("ORCHESTRA_DIR"):
        return os.environ["ORCHESTRA_DIR"]
    from orchestra_cli.settings import data_dir as _data_dir
    return str(_data_dir())


def paths(base: str | None = None, agent: str = "grok-bot", shared: bool = False) -> dict:
    """shared: a one-seat install keeps the original grok-bot-webhook.env / .json whatever its agent is called
    (an install with agent = "my-bot" keeps its URL, key and sent ids). Several seats: one file pair per seat."""
    base = base or data_dir()
    state = os.path.join(base, "state")
    stem = env_stem(state, agent, shared)
    return {"env": os.path.join(state, f"{stem}-webhook.env"),
            "state": os.path.join(state, f"{stem}-webhook.json"),
            "kill": os.path.join(state, "GROK_BOT_WEBHOOK_DISABLED"),
            "rings": os.path.join(base, "logs", "doorbell-rings.jsonl"),
            "db": os.environ.get("MSG_DB_PATH") or os.path.join(state, "tasks.db")}


def env_stem(state_dir: str, agent: str, shared: bool) -> str:
    """The seat's own <agent>-webhook.env always wins (a seat never rings with another seat's URL and key, e.g.
    after an install drops to one seat); a one-seat install without one keeps the original grok-bot files."""
    if not shared or os.path.exists(os.path.join(state_dir, f"{agent}-webhook.env")):
        return agent
    return "grok-bot"


def ring_id(agent: str, ids) -> str:
    """The same seat + id set always rings with the same id: a bot can drop a repeat (at-least-once delivery)."""
    return hashlib.sha256((agent + "\0" + "\0".join(sorted(ids))).encode()).hexdigest()[:32]


def log_ring(path: str | None, agent: str, ids, now: float | None = None) -> None:
    """One accepted ring as a JSON line (ids only). A log that cannot be written never stops a ring."""
    if not path:
        return
    ts = datetime.fromtimestamp(now if now is not None else time.time(), timezone.utc).isoformat(timespec="milliseconds")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as fh:
            fh.write(json.dumps({"ts": ts, "agent": agent, "ids": sorted(ids)}) + "\n")
    except OSError as e:
        log(f"ring log not written: {e}")


def ensure_env_file(path: str) -> None:
    """Create a mode-600 placeholder file. Never overwrite an existing one."""
    if os.path.exists(path):
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, ENV_TEMPLATE.encode())
    finally:
        os.close(fd)


def loose_permissions(path: str) -> bool:
    """True when the credentials file is readable or writable by anyone but its owner."""
    try:
        return bool(os.stat(path).st_mode & 0o077)
    except OSError:
        return False


def read_env(path: str) -> dict:
    """The file's KEY=value pairs, or {} when it is missing or its permissions are looser than 600
    (the key would be exposed; nothing is posted until it is chmod 600)."""
    if loose_permissions(path):
        return {}
    vals = {}
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        return {}
    return vals


def webhook_config(env: dict) -> tuple[str, str] | None:
    """(url, key) when both are set, not placeholders, and the URL is https; else None."""
    url = (env.get("GROKBOT_WEBHOOK_URL") or "").strip()
    key = (env.get("GROKBOT_WEBHOOK_KEY") or "").strip()
    if not url or not key or url == PLACEHOLDER or key == PLACEHOLDER:
        return None
    if not url.startswith("https://"):
        return None
    return url, key


def load_state(path: str) -> dict:
    try:
        with open(path) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: str, d: dict) -> None:
    if load_state(path) == d:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(d, fh)
    os.replace(tmp, path)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it could carry the bearer key to an http:// or another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def post_once(url: str, key: str, payload: dict, timeout: float = 15.0) -> int:
    """Return the HTTP status, or 0 on a network error. Never logs the key. A redirect is not
    followed: its 3xx status is returned (not a success), so the ids stay unreported."""
    data = json.dumps(payload).encode()
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
               "User-Agent": "orchestraos-grok-bot-webhook"}
    if payload.get("ring_id"):
        headers["Idempotency-Key"] = str(payload["ring_id"])
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            resp.read()
            return int(resp.status)
    except urllib.error.HTTPError as e:
        return int(e.code)
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0


def post_with_retry(url: str, key: str, payload: dict, attempts: int = 3, sleep=time.sleep) -> bool:
    delay = 1.0
    for i in range(attempts):
        code = post_once(url, key, payload)
        if 200 <= code < 300:
            return True
        log(f"POST failed status={code} attempt={i + 1}/{attempts}")
        if i + 1 < attempts:
            sleep(delay)
            delay *= 2
    return False


class _Poll:
    """Where inotify is unavailable (macOS): wake every `every` seconds and re-count."""

    def __init__(self, every: float):
        self.every = every

    def wait(self, timeout: float) -> set:
        time.sleep(min(timeout, self.every))
        return set(DB_NAMES)


def watcher(db: str, poll_s: float = 10.0):
    try:
        return Inotify(os.path.dirname(db), IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE)
    except (OSError, AttributeError):
        log(f"inotify unavailable; re-counting every {poll_s:.0f}s")
        return _Poll(poll_s)


def _state_doc(sent: set, seat: dict | None) -> dict:
    doc = {"sent": sorted(sent)}
    if seat:
        rung = {i: t for i, t in (seat.get("rung_at") or {}).items() if i in sent}
        if rung:
            doc["rung_at"] = rung
        if seat.get("fails"):
            doc["fails"] = seat["fails"]
        if seat.get("fail_alarmed"):
            doc["fail_alarmed"] = True
        alarmed = sorted(set(seat.get("unread_alarmed") or set()) & sent)
        if alarmed:
            doc["unread_alarmed"] = alarmed
    return doc


def _say_other_tenants(db: str, agent: str, tenant, seat: dict) -> None:
    """Name pending mail for `agent` stored under tenants this doorbell does not read (counts only), once per change:
    otherwise that seat is never rung and nothing says why."""
    other = unread_other_tenants(db, agent, tenant)
    if other != seat.get("other_tenants", {}) and other:
        log(f"{sum(other.values())} pending row(s) for {agent} under tenant(s) {sorted(other)} are NOT read here "
            f"(reads {[tenant] if tenant else read_tenants()}); add them to [messages] also_read if they are this install's")
    seat["other_tenants"] = other


def check_once(p: dict, agent: str, tenant: str, sent: set, attempts: int = 3, seat: dict | None = None,
               now=time.time) -> tuple[set, bool]:
    """One pass: post the ids not reported yet. Returns (sent ids, still owing a POST). With `seat` (a dict this
    keeps across passes): rung_at {id: epoch} for each accepted ring, fails = passes in a row that failed, and
    pending = the ids still waiting (for the unread alarm)."""
    cfg = webhook_config(read_env(p["env"]))
    if cfg is None or os.path.exists(p["kill"]):
        return sent, False
    ids = pending_ids(p["db"], agent, tenant)
    if seat is not None:
        _say_other_tenants(p["db"], agent, tenant, seat)
        seat["pending"] = set(ids)
        # Only mail still waiting matters for the unread alarm: what was read drops out (memory stays bounded).
        seat["rung_at"] = {i: t for i, t in (seat.get("rung_at") or {}).items() if i in seat["pending"]}
        seat["unread_alarmed"] = set(seat.get("unread_alarmed") or set()) & seat["pending"]
    sent = sent & set(ids)
    fresh = [i for i in ids if i not in sent]
    if not fresh:
        if seat is not None:
            seat["fails"] = 0
            seat["fail_alarmed"] = False     # the streak is over: the next one alarms again (saved below)
        save_state(p["state"], _state_doc(sent, seat))
        return sent, False
    url, key = cfg
    ok = post_with_retry(url, key, {"agent": agent, "pending": len(ids), "new_ids": fresh,
                                    "ring_id": ring_id(agent, fresh)}, attempts=attempts)
    if ok:
        sent = sent | set(fresh)
        t = now()
        log_ring(p.get("rings"), agent, fresh, t)
        if seat is not None:
            seat.setdefault("rung_at", {}).update({i: t for i in fresh})
            seat["fails"] = 0
            seat["fail_alarmed"] = False
        log(f"{agent}: posted {len(fresh)} new id(s), {len(ids)} pending")
    else:
        if seat is not None:
            seat["fails"] = int(seat.get("fails") or 0) + 1
        log(f"{agent}: POST not accepted; ids stay unsent and will be retried")
    save_state(p["state"], _state_doc(sent, seat))
    return sent, not ok


FAIL_ALARM_AT = 3          # passes in a row whose POST failed
UNREAD_ALARM_S = 300.0     # a rung message still pending this long


def alarms_due(agent: str, seat: dict, now: float, send=lambda subject, body: True) -> list[tuple[str, str]]:
    """Send each alarm owed now through `send(subject, body) -> bool` (ids only) and return the ones sent. An
    alarm is marked done only when `send` says it went, so a failed one is tried on the next pass; the marks are
    saved with the seat's state, so a restart does not repeat them. The failure alarm fires once per streak
    (re-armed by a successful ring), the unread alarm once per message."""
    out = []
    fails = int(seat.get("fails") or 0)
    if fails == 0:
        seat["fail_alarmed"] = False
    if fails >= FAIL_ALARM_AT and not seat.get("fail_alarmed"):
        subj = f"doorbell: {agent} ring failing ({fails} passes in a row)"
        body = (f"The doorbell POST for {agent} has failed {fails} passes in a row; its new mail is not being "
                f"announced. Ids waiting: {', '.join(sorted(seat.get('pending') or [])) or 'none'}.")
        if send(subj, body):
            seat["fail_alarmed"] = True
            out.append((subj, body))
    pending = seat.get("pending") or set()
    alarmed = seat.setdefault("unread_alarmed", set())
    late = sorted(i for i, t in (seat.get("rung_at") or {}).items()
                  if i in pending and i not in alarmed and now - float(t) >= UNREAD_ALARM_S)
    if late:
        subj = f"doorbell: {agent} has rung mail unread > {int(UNREAD_ALARM_S // 60)} min"
        body = (f"{agent} was rung and has not read {len(late)} message(s) after {int(UNREAD_ALARM_S // 60)} min: "
                f"{', '.join(late)}.")
        if send(subj, body):
            alarmed.update(late)
            out.append((subj, body))
    return out


def seats_due(seats: dict, fresh_mail: bool, timed_out: bool, now: float) -> list:
    """Which seats to check this wake, in order. A seat in backoff (owing, its next try not due) waits even when
    new mail lands anywhere in the store, so a broken bot never delays the others; seats with nothing owed go
    first. Fresh mail or the periodic re-check: every seat not in backoff. Otherwise only owed seats now due."""
    ready = [ag for ag, sd in seats.items() if not (sd.get("owing") and now < sd.get("next_try", 0.0))]
    if not (fresh_mail or timed_out):
        ready = [ag for ag in ready if seats[ag].get("owing")]
    return sorted(ready, key=lambda ag: bool(seats[ag].get("owing")))


def send_alarm(to: str, subject: str, body: str) -> bool:
    """Mail the alarm through msg_store (body by file, never argv). False when it could not be sent."""
    fd, path = tempfile.mkstemp(prefix="doorbell-alarm-", suffix=".txt")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(body)
        r = subprocess.run([sys.executable, os.path.join(ROOT, "msg_store.py"), "send", "--from", "doorbell", "--to", to,
                            "--type", "alert", "--priority", "high", "--subject", subject, "--body-file", path],
                           capture_output=True, text=True, timeout=30)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="POST a webhook when the Grok Bot's mailbox has new mail")
    ap.add_argument("--agent", action="append", help="a seat to ring for; repeat for several (default grok-bot)")
    ap.add_argument("--tenant", default=None,
                    help="strict: only this tenant (default: the install's tenant + [messages] also_read)")
    ap.add_argument("--debounce-s", type=float, default=2.0)
    ap.add_argument("--safety-s", type=float, default=120.0)
    ap.add_argument("--retry-s", type=float, default=30.0, help="re-check this often while a POST is owed")
    ap.add_argument("--attempts", type=int, default=3)
    ap.add_argument("--alarm-to", default=None, help="seat that gets ring-failure and unread alarms (ids only)")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    agents = list(dict.fromkeys(a.agent or ["grok-bot"]))
    seats = {}
    for ag in agents:
        p = paths(agent=ag, shared=len(agents) == 1)
        ensure_env_file(p["env"])
        st0 = load_state(p["state"])
        seats[ag] = {"p": p, "sent": set(st0.get("sent") or []), "rung_at": dict(st0.get("rung_at") or {}),
                     "fails": int(st0.get("fails") or 0), "fail_alarmed": bool(st0.get("fail_alarmed")),
                     "unread_alarmed": set(st0.get("unread_alarmed") or []),
                     "owing": False, "next_try": 0.0, "wait": a.retry_s}
        if loose_permissions(p["env"]):
            log(f"{p['env']} is readable by others: chmod 600 it; nothing is posted for {ag} until then")
        elif webhook_config(read_env(p["env"])) is None:
            log(f"{ag}: webhook not configured: set the URL and key its bot app gives you in {p['env']}")
        else:
            log(f"watching {p['db']} for {ag} (pid {os.getpid()})")

    def one_pass(ag: str, sd: dict) -> None:
        sd["sent"], owing = check_once(sd["p"], ag, a.tenant, sd["sent"], a.attempts, seat=sd)
        t = time.time()
        if owing:
            sd["next_try"] = t + sd["wait"]
            sd["wait"] = min(sd["wait"] * 2, 60.0)
        else:
            sd["wait"] = a.retry_s
        sd["owing"] = owing
        if a.alarm_to:
            def _send(subj, body):
                ok = send_alarm(a.alarm_to, subj, body)
                log(f"alarm to {a.alarm_to}: {subj} ({'sent' if ok else 'NOT sent; tried again next pass'})")
                return ok
            if alarms_due(ag, sd, t, send=_send):
                save_state(sd["p"]["state"], _state_doc(sd["sent"], sd))

    if a.once:
        owing_any = False
        for ag, sd in seats.items():
            try:
                one_pass(ag, sd)
            except sqlite3.Error as e:
                log(f"db read failed: {e}")
                return 1
            owing_any = owing_any or sd["owing"]
        return 1 if owing_any else 0
    w = watcher(next(iter(seats.values()))["p"]["db"])
    while True:
        owing = [sd for sd in seats.values() if sd["owing"]]
        timeout = max(1.0, min(sd["next_try"] for sd in owing) - time.time()) if owing else a.safety_s
        if a.alarm_to and any(sd["rung_at"] for sd in seats.values()):
            timeout = min(timeout, 60.0)      # the unread alarm needs a look at least once a minute
        names = w.wait(timeout)
        fresh_mail = bool(names & DB_NAMES) if names else False
        if fresh_mail:
            time.sleep(a.debounce_s)
        for ag in seats_due(seats, fresh_mail, not names, time.time()):
            sd = seats[ag]
            try:
                one_pass(ag, sd)
            except sqlite3.Error as e:
                log(f"db read failed: {e}")
                sd["owing"] = False


if __name__ == "__main__":
    sys.exit(main())
