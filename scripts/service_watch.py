#!/usr/bin/env python3
"""Down alarm for `orchestra up`'s services (an `orchestra up` beat, every 60 s; [service_watch] enabled).

    python3 scripts/service_watch.py --svc gateway=127.0.0.1:8890 --svc arturo_native=127.0.0.1:5076 \
        [--alarm-to gm] [--down-after 600]

A service whose port does not accept a connection for --down-after seconds gets ONE alarm for that outage: a mail to
the alarm seat and one card ("<service> is down"). When the port answers again the card is closed by the server, one
"back up" mail goes out, and the next outage alarms again. A blip shorter than --down-after says nothing.

Why (2027-01-01): after a box crash the native voice service stayed down three days and nothing said so. The
supervisor restarts what dies, but a service that cannot start (or one it does not run) was silent.
State: <data dir>/state/service-watch.json (ids and times only)."""
import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = os.path.dirname(os.path.abspath(__file__))
FROM = "service-watch"
DOWN_AFTER_S = 600
CONNECT_TIMEOUT_S = 2.0
LABELS = {"gateway": "The gateway", "api": "The API", "dashboard": "The dashboard", "arturo": "Arturo's relay",
          "arturo_native": "Arturo's native voice service"}


def parse_svc(spec):
    """'name=host:port' -> (name, host, port)."""
    name, _, addr = spec.partition("=")
    host, _, port = addr.rpartition(":")
    return name, host, int(port)


def port_answers(host, port):
    try:
        with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S):
            return True
    except OSError:
        return False


def load_state(path):
    try:
        d = json.loads(Path(path).read_text())
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001 — no file or a torn one: start clean (an outage is re-timed from now)
        return {}


def save_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, path)


def _mins(s):
    return max(1, int(round(s / 60)))


def tick(services, state, now, *, check, mail, file_card, resolve_card, down_after=DOWN_AFTER_S):
    """One pass. `state` is changed in place: {name: {down_since, mailed, card}} for services that are down."""
    for name, host, port in services:
        label = LABELS.get(name, name)
        s = state.get(name)
        if check(host, port):
            if s and (s.get("mailed") or s.get("card")):
                if s.get("card"):
                    resolve_card(s["card"], "BACK UP (port answers again, checked by service-watch)")
                mail(f"service-watch: {name} is back up after {_mins(now - s['down_since'])} min",
                     f"{label} ({host}:{port}) answers again. It was down from {_iso(s['down_since'])} "
                     f"to {_iso(now)}. Its card is closed.")
            state.pop(name, None)
            continue
        if s is None:
            s = state[name] = {"down_since": now, "mailed": False, "card": None}
        if now - s["down_since"] < down_after:
            continue
        if not s.get("card"):
            s["card"] = file_card(name, label, s["down_since"])
        if not s.get("mailed"):
            s["mailed"] = bool(mail(
                f"service-watch: {name} DOWN {_mins(now - s['down_since'])} min",
                f"{label} ({host}:{port}) has not accepted a connection since {_iso(s['down_since'])} "
                f"({_mins(now - s['down_since'])} min). Card: {s.get('card') or 'not filed'}. "
                f"orchestra up restarts a service it runs; if it is not coming back, look at "
                f"<data dir>/logs/{name}.log and `orchestra status`."))
    return state


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def send_mail(to):
    def _send(subject, body):
        """Through msg_store (body by file, never argv). False when it could not be sent (tried again next pass)."""
        fd, path = tempfile.mkstemp(prefix="service-watch-", suffix=".txt")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(body)
            r = subprocess.run([sys.executable, os.path.join(os.path.dirname(ROOT), "msg_store.py"), "send", "--from", FROM,
                                "--to", to, "--type", "alert", "--priority", "high", "--subject", subject,
                                "--body-file", path], capture_output=True, text=True, timeout=30)
            return r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
    return _send


def card_functions(store=None):
    if store is None:
        sys.path.insert(0, ROOT)
        from approval_schema import ApprovalStore
        store = ApprovalStore()

    def file_card(name, label, down_since):
        task = f"{label} is down"
        summary = (f"Decide by: when you can · If no answer: it stays down; this card closes by itself when it is back"
                   f" · Cost of waiting: nothing that needs it works. {label} has not answered since "
                   f"{_iso(down_since)}. gm has the alarm; this card is so you can see it.")
        return store.create(from_agent=FROM, question=task, worker_kind="pane", op_key=f"service_down:{name}:"
                            f"{int(down_since)}", options=["done", "cant", "snooze"], feature="service watch",
                            kind="human_task", block_task=task, summary=summary, origin="service_watch")

    def resolve_card(rid, line):
        return store.resolve_server_card(rid, "human_task", line)
    return file_card, resolve_card


def main(argv=None):
    ap = argparse.ArgumentParser(description="alarm when an orchestra up service stays down")
    ap.add_argument("--svc", action="append", default=[], help="name=host:port; repeat")
    ap.add_argument("--alarm-to", default="gm")
    ap.add_argument("--down-after", type=int, default=DOWN_AFTER_S)
    a = ap.parse_args(argv)
    data = Path(os.environ.get("ORCHESTRA_DIR") or os.path.expanduser("~/.orchestra"))
    path = data / "state" / "service-watch.json"
    state = load_state(path)
    file_card, resolve_card = card_functions()
    tick([parse_svc(s) for s in a.svc], state, time.time(), check=port_answers, mail=send_mail(a.alarm_to),
         file_card=file_card, resolve_card=resolve_card, down_after=a.down_after)
    save_state(path, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
