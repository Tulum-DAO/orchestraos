"""send_shipper.py — carries signed send requests from the approval server's spool to the sending device's outbox.

The answer path (send_approval.on_answer) writes `<spool>/<card_id>.send.json`. This copies each one to the outbox
on the sending device over ssh, the way the device's helper reads it: written to `.<card_id>.send.json.tmp` (a dot
name the helper ignores), then renamed to `<card_id>.send.json`. A request that arrived is moved to `<spool>/shipped/`;
one whose approval expired before it could be delivered is moved to `<spool>/expired/` (the card's author files a
fresh card); a failed copy stays in the spool and is tried again on the next run.

One run at a time: a run takes an exclusive lock on `<spool>/.ship.lock` and a run that finds it held does nothing.
At-least-once, not exactly-once: an ssh that fails AFTER the remote rename (a reset, the timeout firing at that
moment) leaves the request here and it is shipped again. The device's helper MUST keep the card ids it has sent and
refuse a repeat (the card id is inside the signed bytes, so it cannot be changed to slip past that).

Config (env, by reference; nothing is assumed): ORCHESTRA_SEND_TARGET (ssh destination, user@host),
ORCHESTRA_SEND_OUTBOX (the outbox directory on that device), ORCHESTRA_SEND_SSH_KEY (identity file). Without a target
nothing is shipped. Usage: send_shipper.py [--once]
"""
from __future__ import annotations

import fcntl
import json
import os
import shlex
import subprocess
import sys
import time

import send_approval

SSH_TIMEOUT_S = 20


def _config():
    return (os.environ.get("ORCHESTRA_SEND_TARGET"), os.environ.get("ORCHESTRA_SEND_OUTBOX"),
            os.environ.get("ORCHESTRA_SEND_SSH_KEY"))


def ssh_put(target: str, outbox: str, key: str | None, name: str, data: bytes) -> bool:
    """Write `data` to outbox/.<name>.tmp on `target`, then rename it to outbox/<name>. True when the rename ran."""
    tmp = shlex.quote(os.path.join(outbox, f".{name}.tmp"))
    final = shlex.quote(os.path.join(outbox, name))
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", f"ConnectTimeout={SSH_TIMEOUT_S}"]
    if key:
        cmd += ["-i", key]
    cmd += [target, f"umask 077 && cat > {tmp} && mv -f {tmp} {final}"]
    try:
        return subprocess.run(cmd, input=data, capture_output=True, timeout=SSH_TIMEOUT_S * 3).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def run_once(spool: str | None = None, *, now=None, put=None, config=None) -> dict:
    spool = spool or send_approval.spool_dir()
    try:
        fd = os.open(os.path.join(spool, ".ship.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    except FileNotFoundError:
        return {"shipped": [], "expired": [], "waiting": []}
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"shipped": [], "expired": [], "waiting": [], "busy": True}   # another run is shipping
        return _ship(spool, now=now, put=put, config=config)
    finally:
        os.close(fd)


def _ship(spool: str, *, now=None, put=None, config=None) -> dict:
    now = time.time() if now is None else now
    target, outbox, key = config if config is not None else _config()
    put = put or ssh_put
    out = {"shipped": [], "expired": [], "waiting": []}
    try:
        names = sorted(n for n in os.listdir(spool) if n.endswith(".send.json") and not n.startswith("."))
    except FileNotFoundError:
        return out
    for name in names:
        path = os.path.join(spool, name)
        try:
            with open(path, "rb") as f:
                data = f.read()
            expires_at = int(json.loads(data)["approval"]["expires_at"])
        except (OSError, ValueError, KeyError, TypeError):
            continue                                    # unreadable: left alone for a person to look at
        if now >= expires_at:
            os.makedirs(os.path.join(spool, "expired"), mode=0o700, exist_ok=True)
            os.replace(path, os.path.join(spool, "expired", name))
            out["expired"].append(name)
        elif target and outbox and put(target, outbox, key, name, data):
            os.makedirs(os.path.join(spool, "shipped"), mode=0o700, exist_ok=True)
            os.replace(path, os.path.join(spool, "shipped", name))
            out["shipped"].append(name)
        else:
            out["waiting"].append(name)
    return out


if __name__ == "__main__":
    print(json.dumps(run_once()), flush=True)
    sys.exit(0)
