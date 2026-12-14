"""Tell people when Jev's provider cannot answer: gm by mail at most once an hour, and the operator by one card per
paid-provider outage.

Without this a credit outage (HTTP 402 for days) was silent: interactive seats fail open and say nothing, and a
headless run that fails closed just stops. The mail and the card name the error class, status and provider only:
never a command, a path or any tool output.

Mail: every provider error (no key, unreachable, timeout, any HTTP status, retries exhausted), the first at once, then
at most once an hour while it keeps failing.

Card: an outage only the operator can end (HTTP 402 credits, 401/403 the key or account is refused, no key at all)
opens ONE "waiting on you" card per outage. The first good answer after it retires the card. The card is filed and
retired by a detached `python3 -m jev.alarm sync` run from scripts/ (serialised by a lock), so a hook never waits on
it. Never `python3 scripts/jev/alarm.py`: that puts this package's types.py ahead of the stdlib's.

Environment:
  JEV_ALARM_TO      the seat that gets the mail, default "gm"; "off" sends no mail and files no card
  JEV_CARD_FROM     the seat the card is filed for (its author), default "gm"; "off" files no card
  JEV_ALARM_STATE   the file that remembers the last alarm, default $ORCHESTRA_DIR/state/jev/provider-alarm.json;
                    the outage and card files sit next to it
  ORCHESTRA_ROOT    the code checkout holding msg_store.py and scripts/approval.py; else this tree's own root, else
                    the default install ~/orchestraos. Both run by their real path, never imported, so no file of
                    that name has to sit in (and shadow imports from) the tree this hook runs from.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime

EVERY_S = 3600.0
SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(SCRIPTS)
INSTALL_DEFAULT = "~/orchestraos"
PAID_STATUSES = {401, 402, 403}


def state_path() -> str:
    explicit = os.environ.get("JEV_ALARM_STATE")
    if explicit:
        return explicit
    base = os.environ.get("ORCHESTRA_DIR") or os.path.expanduser("~/.orchestra")
    return os.path.join(base, "state", "jev", "provider-alarm.json")


def _beside(name: str) -> str:
    return os.path.join(os.path.dirname(state_path()) or ".", name)


def outage_path() -> str:
    """Exists while a paid-provider outage is open (written by the hooks)."""
    return _beside("provider-outage.json")


def card_path() -> str:
    """The open card's id (written only by `python3 -m jev.alarm sync`, under the lock)."""
    return _beside("provider-card.json")


def _code_file(rel: str) -> str | None:
    for root in (os.environ.get("ORCHESTRA_ROOT"), ROOT, os.path.expanduser(INSTALL_DEFAULT)):
        if root and os.path.isfile(os.path.join(root, rel)):
            return os.path.join(root, rel)
    return None


def _detach(argv: list, cwd: str | None = None) -> bool:
    """Start argv and do not wait for it: a hook must never stall on mail or a card."""
    try:
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, cwd=cwd)
        return True
    except OSError:
        return False


def _send(to: str, subject: str, body: str) -> bool:
    store = _code_file("msg_store.py")
    if not store:
        return False
    return _detach([sys.executable, store, "send", "--from", "jev-guard", "--to", to, "--type", "alert",
                    "--priority", "high", "--subject", subject, "--body", body])


def sync_command() -> tuple:
    """(argv, cwd) of the detached sync. As a module from scripts/, never as a file path: a script's own directory
    goes first on sys.path, and this package's types.py would then shadow the stdlib (it dies at `import json`)."""
    return [sys.executable, "-m", "jev.alarm", "sync"], SCRIPTS


def _spawn_sync() -> bool:
    return _detach(*sync_command())


def describe(err: BaseException) -> str:
    status = getattr(err, "status", None)
    return f"{type(err).__name__}" + (f" HTTP {status}" if status else "")


def paid_outage(err: BaseException) -> bool:
    """An outage only the operator can end: out of credits, the key or account refused, or no key at all."""
    return getattr(err, "status", None) in PAID_STATUSES or type(err).__name__ == "JevConfigError"


def _card_from() -> str:
    if (os.environ.get("JEV_ALARM_TO") or "").strip() == "off":
        return ""
    who = (os.environ.get("JEV_CARD_FROM") or "gm").strip()
    return "" if who == "off" else who


def _write_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — absent or unreadable reads as empty; the caller decides what that means
        return {}


def _open_outage(err: BaseException, now: float) -> bool:
    """Mark the outage open. True only for the one hook that opened it (O_EXCL), so one busy minute files one card."""
    path = outage_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except OSError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"since": now, "error": describe(err), "provider": str(getattr(err, "provider", "") or "")}, fh)
    return True


def provider_error(err: BaseException) -> None:
    """Note one provider error: open the outage card if it is a paid outage, and mail the alarm seat when the last
    alarm is an hour old or more. Never raises."""
    try:
        _provider_error(err)
    except Exception:  # noqa: BLE001 — telling people must never break the hook
        pass


def _provider_error(err: BaseException) -> None:
    to = (os.environ.get("JEV_ALARM_TO") or "gm").strip()
    if not to or to == "off":
        return
    now = time.time()
    paid = paid_outage(err) and bool(_card_from())
    if paid and _open_outage(err, now):
        _spawn_sync()
    path = state_path()
    try:
        last = float(_read_json(path).get("last") or 0)
    except (TypeError, ValueError):
        last = 0.0
    if last > now:   # a clock set back (or a bad file) must not silence the alarm for good
        last = 0.0
    if now - last < EVERY_S:
        return
    try:   # mark first, so the many hooks of one busy minute send one mail between them
        _write_json(path, {"last": now, "error": describe(err)})
    except OSError:
        return   # cannot remember it: stay quiet rather than mail on every tool call
    if paid:
        _spawn_sync()   # hourly retry, in case filing the card failed the first time
    what = describe(err)
    _send(to, f"Jev provider failing: {what}",
          f"Jev's provider could not answer ({what}). Until it answers, interactive seats run unscreened (fail open) and "
          f"unattended runs stop at their first screened call (fail closed). Next alarm in an hour if it is still "
          f"failing. Error: {what}.")


def provider_ok() -> None:
    """A good answer: close an open outage, and retire its card. One stat when nothing is open. Never raises."""
    try:
        os.remove(outage_path())
    except OSError:
        return
    _spawn_sync()


# ---------------------------------------------------------------- the card (run detached: `python3 -m jev.alarm sync`)

def _operator_zone() -> tuple:
    """(tz, label) for the operator: ORCHESTRA_OPERATOR_TZ, else the location file, else the host's zone."""
    from zoneinfo import ZoneInfo
    tz = (os.environ.get("ORCHESTRA_OPERATOR_TZ") or "").strip()
    if tz:
        return tz, (os.environ.get("ORCHESTRA_OPERATOR_TZ_LABEL") or "").strip() or tz
    state = os.path.join(os.path.expanduser(os.environ.get("ORCHESTRA_DIR") or "~/.orchestra"), "state")
    for path in (os.environ.get("ORCHESTRA_OPERATOR_LOCATION_FILE"), os.path.join(state, "operator-location.json"),
                 os.path.join(state, "shaw-location.json")):
        loc = _read_json(path) if path else {}
        try:
            ZoneInfo(loc["tz"])
            return loc["tz"], loc.get("label") or loc["tz"]
        except Exception:  # noqa: BLE001 — a missing or bad file: try the next
            continue
    host = datetime.now().astimezone()
    return getattr(host.tzinfo, "key", None) or "UTC", host.strftime("%Z") or "local"


def card_text(outage: dict, now: float) -> tuple:
    """(task, summary). Same day: an outage stops every unattended run, so the operator decides today."""
    from zoneinfo import ZoneInfo
    tz, label = _operator_zone()
    end = datetime.fromtimestamp(now, ZoneInfo(tz)).replace(hour=23, minute=59, second=0, microsecond=0)
    provider = outage.get("provider") or "Jev's provider"
    error = str(outage.get("error") or "")
    if "HTTP 402" in error:
        task = f"Jev safety check is failing: {provider} is out of credits. Top it up."
    elif "JevConfigError" in error:
        task = (f"Jev safety check is failing: there is no {provider} key. Add one." if outage.get("provider")
                else "Jev safety check is failing: it has no provider key. Add one.")
    else:
        task = f"Jev safety check is failing: {provider} refuses the key ({error.split(' ', 1)[-1]}). Check the key and account."
    summary = (f"Decide by: {end.strftime('%a %d %b %H:%M')} {label} · If no answer: unattended runs keep stopping at their "
               f"first screened call and interactive seats run unscreened · Cost of waiting: no safety screening until "
               f"it is fixed.\n\nThis card closes itself on the first good answer from {provider}. Error: {error}.")
    return task, summary


def _approval(args: list) -> subprocess.CompletedProcess:
    script = _code_file(os.path.join("scripts", "approval.py"))
    if not script:
        raise OSError("approval.py not found")
    # No TMUX_PANE: the card is filed for JEV_CARD_FROM, not for whichever seat's hook noticed the outage.
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    return subprocess.run([sys.executable, script] + args, capture_output=True, text=True, timeout=60, env=env,
                          stdin=subprocess.DEVNULL)


def _whole(since) -> int:
    """The outage's start as whole seconds for its card's op key; a value that is no number keys as 0."""
    try:
        return int(float(since or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def sync() -> int:
    """Make the card match the outage: open with no card -> file one; card with no outage -> retire it."""
    import fcntl
    who = _card_from()
    lock = _beside("provider-card.lock")
    os.makedirs(os.path.dirname(lock) or ".", exist_ok=True)
    with open(lock, "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        for _ in range(3):   # re-check: the outage may open or close while a card call runs
            outage = _read_json(outage_path()) if os.path.exists(outage_path()) else None
            card = _read_json(card_path())
            if outage is not None and not card.get("id") and who:
                task, summary = card_text(outage, time.time())
                op_key = f"jev-provider-outage-{_whole(outage.get('since'))}"
                try:
                    p = _approval(["human-task", "--from", who, "--task", task, "--op-key", op_key,
                                   "--feature", "jev-provider-outage", "--urgency", "2", "--summary", summary])
                except (OSError, subprocess.SubprocessError):
                    return 1   # the next hourly alarm retries
                rid = (p.stdout or "").strip().splitlines()[-1:] or [""]
                if p.returncode != 0 or not rid[0].startswith("apr_"):
                    return 1
                _write_json(card_path(), {"id": rid[0], "from": who, "op_key": op_key})
            elif outage is None and card.get("id"):
                try:
                    _approval(["retire", "--id", card["id"], "--from", card.get("from") or who or "gm",
                               "--reason", "Jev's provider answered again; nothing to do."])
                except (OSError, subprocess.SubprocessError):
                    pass
                try:   # retired, answered, or not retirable: this outage is over, and the next one gets its own card
                    os.remove(card_path())
                except OSError:
                    pass
            else:
                return 0
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["sync"]:
        sys.exit(sync())
    print("usage: python3 -m jev.alarm sync   (from scripts/)", file=sys.stderr)
    sys.exit(2)
