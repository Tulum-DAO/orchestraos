#!/usr/bin/env python3
"""Watch the host's Claude login and ask the person to sign in again before it runs out (gm GO msg_1f198542).

A plain beat job (orchestra supervisor, every 2 min). No Claude anywhere in it, so it works when every seat is down.
  - Early warning, quiet: a "Sign in to Claude again" card 72 h before the login's refresh expiry; Telegram only at
    24 h and at 2 h, once each.
  - Expired (the refresh expiry passed, or a known failure line in a watched log confirmed by one `claude -p` probe,
    at most one probe per 10 min): the card (phase outage), Telegram once, and again after 2 h if still out.
  - Signed in again (the expiry moved forward): every open sign-in card is closed by the server and the state resets.
One episode per login (keyed by its refresh expiry), kept in $ORCHESTRA_DIR/state/auth-watch.json. Texts carry the
dashboard link, never a code. Telegram goes through a configured command (AUTH_WATCH_NOTIFY_CMD, default
scripts/tg-notify.sh when $ORCHESTRA_DIR/.env.telegram exists), so it works when cards and gm are down.
"""
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import claude_auth as CA  # noqa: E402

KIND = "claude_auth"
FROM = "auth-watch"
CARD_AT_S = 72 * 3600
TG_AT_S = (24 * 3600, 2 * 3600)
OUTAGE_AGAIN_S = 2 * 3600
PROBE_EVERY_S = 600
RETRY_S = 600
TAIL_BYTES = 64 * 1024
# What a Claude call prints when the login is gone (dream.log 10:49Z and the arturo canary on 12-19).
FAILURE_RE = re.compile(r"OAuth session expired|OAuth token has expired|Please run /login|"
                        r"Failed to authenticate: OAuth", re.I)


def data_dir():
    return Path(os.environ.get("ORCHESTRA_DIR") or os.environ.get("ORCH_DIR") or os.path.expanduser("~/.orchestra"))


def state_path():
    return data_dir() / "state" / "auth-watch.json"


def load_state():
    try:
        return json.loads(state_path().read_text())
    except (OSError, ValueError):
        return {}


def save_state(st):
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, sort_keys=True))
    os.replace(tmp, p)


def watched_logs():
    """Log files whose tails can carry the failure line: AUTH_WATCH_LOGS (colon list), else the data dir's logs."""
    raw = os.environ.get("AUTH_WATCH_LOGS")
    if raw is not None:
        return [Path(x) for x in raw.split(":") if x]
    return sorted((data_dir() / "logs").glob("*.log"))


def failure_in_logs(offsets):
    """True when a failure line was written to a watched log since the last look. `offsets` ({path: bytes read}) is
    updated in place, so a line is looked at once, never again while it sits in the tail of a busy log. A first look
    at a file reads only its last TAIL_BYTES; a file that shrank (rotated) is read from its start."""
    hit = False
    for p in watched_logs():
        try:
            size = p.stat().st_size
            prev = offsets.get(str(p))
            start = size - TAIL_BYTES if prev is None else (0 if size < prev else prev)
            start = max(0, start)
            if size > start:
                with p.open("rb") as f:
                    f.seek(start)
                    if FAILURE_RE.search(f.read(size - start).decode("utf-8", "replace")):
                        hit = True
            offsets[str(p)] = size
        except (OSError, TypeError, ValueError):
            continue
    return hit


def probe_fails(env=None):
    """One real `claude -p` round trip. True only when it fails with the login's own words (a slow or busy Claude
    is not an outage)."""
    env = dict(os.environ if env is None else env)
    try:
        p = CA.run_probe(["claude", "-p", "Reply with the single word OK."], env, 120)   # the login only
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode != 0 and bool(FAILURE_RE.search((p.stdout or "") + (p.stderr or "")))


def dashboard_url():
    return os.environ.get("ORCHESTRA_DASHBOARD_URL", "").strip()


def notify(text):
    """Telegram through the configured command; False when none is configured or it failed."""
    cmd = os.environ.get("AUTH_WATCH_NOTIFY_CMD")
    if cmd is None:
        if not (data_dir() / ".env.telegram").exists():
            return False
        cmd = str(HERE / "tg-notify.sh")
    if not cmd.strip():
        return False
    try:
        return subprocess.run(shlex.split(cmd) + [text], capture_output=True, text=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def local_when(t):
    """That time in the operator's own zone, labelled ("Wed 23 Dec 04:28 ET"): never UTC in what a person reads."""
    try:
        from zoneinfo import ZoneInfo
        import limit_event                                   # a checkout without it still warns, in host time
        tz, label = limit_event.operator_zone()
        return datetime.fromtimestamp(t, ZoneInfo(tz)).strftime("%a %d %b %H:%M ") + label
    except Exception:  # noqa: BLE001 — no zone lookup or an unusable zone: the host's local time, still labelled
        d = datetime.fromtimestamp(t).astimezone()
        return d.strftime("%a %d %b %H:%M ") + (d.strftime("%Z") or "local")


def card_menu(phase, state, ref):
    return {KIND: {"phase": phase, "state": state, "refresh_expires_at": CA._iso(ref)}}


def open_cards(store):
    return [r for r in store.pending_to_notify() if r.get("kind") == KIND]


def file_card(store, phase, state, ref):
    """One open sign-in card at a time: an open one is reused (its phase updated in place), never a second."""
    rows = open_cards(store)
    menu = card_menu(phase, state, ref)
    if rows:
        rid = rows[0]["id"]
        c = store._conn()
        try:
            c.execute("UPDATE approval_requests SET menu=? WHERE id=? AND status='pending'", [json.dumps(menu), rid])
            c.commit()
        finally:
            c.close()
        return rid
    link = dashboard_url()
    when = local_when(ref) if ref else "now"
    if phase == "outage":
        summary = ("Claude's login on this server has run out: agents that think with Claude are stuck until you sign "
                   "in again. Tap Start, open the link, sign in, then paste the code back here.")
    else:
        summary = (f"Claude's login on this server runs out {when}. Sign in again before then and nothing stops. "
                   "Tap Start, open the link, sign in, then paste the code back here.")
    if link:
        summary += f" Or use the dashboard: {link}"
    return store.create(FROM, "Sign in to Claude again", "pane", op_key=f"{KIND}:{int(ref or 0)}",
                        options=["Sign in"], summary=summary, kind=KIND, menu=menu, feature="claude sign-in",
                        risk_level="low", origin="auth_watch")


def close_cards(store, line="SIGNED IN again (verified by the server)"):
    return [r["id"] for r in open_cards(store) if store.resolve_server_card(r["id"], KIND, line)]


def _num(v, default=0.0):
    """A number from the state file, or `default` for anything else (a hand-edited or half-written value)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default                # "nan"/"inf" parse as floats and break int()


def _send_once(st, key, now, send, text, did, label):
    """Send `text` unless `key` is done. A failed send is tried again after RETRY_S, never every beat: a notifier that
    delivered but reported a failure must not text every two minutes."""
    if st.get(key):
        return
    if now - _num(st.get(key + "_tried")) < RETRY_S:
        return
    ok = send(text)
    st[key + "_tried"] = now
    if ok:
        st[key] = now
    did.append(f"telegram {label} sent={ok}")


def tick(store=None, now=None, env=None, probe=probe_fails, send=notify):
    """One beat. Returns what it did (for the log and the tests)."""
    from approval_schema import ApprovalStore
    store = store or ApprovalStore()
    now = time.time() if now is None else now
    env = dict(os.environ if env is None else env)
    st = load_state()
    if not isinstance(st, dict):
        st = {}
    state, ref = CA.login_state(now, CA.creds_path(env))
    if ref is None:
        return []                                         # no Claude login on this host: nothing to watch
    key = int(ref)
    did = []
    offsets = st.get("log_offsets") if isinstance(st.get("log_offsets"), dict) else {}
    if st.get("key") is not None and key > int(_num(st.get("key"))) and state != "expired":
        closed = close_cards(store)                       # the login moved forward: signed in again
        did.append(f"signed in again; closed {closed}")
        st = {}
    if st.get("key") != key:
        st = {"key": key}
    st["log_offsets"] = offsets                           # kept across logins: a line is looked at once
    outage = state == "expired" or st.get("probe_failed_key") == key
    seen = failure_in_logs(offsets)
    if seen:
        st["failure_seen"] = now
    if not outage and st.get("failure_seen") and now - _num(st.get("probe_at")) >= PROBE_EVERY_S:
        st["probe_at"] = now
        st.pop("failure_seen", None)
        if probe(env):
            st["probe_failed_key"] = key
            outage = True
            did.append("probe confirmed the login is gone")
        else:
            did.append("failure line in a log, but the probe answered: not an outage")
    link = dashboard_url()
    tail = f" {link}" if link else ""
    if outage:
        o = st.setdefault("outage", {"since": now})
        if not o.get("card"):
            o["card"] = file_card(store, "outage", "expired", ref); did.append(f"outage card {o['card']}")
        if not o.get("tg_first"):
            _send_once(o, "tg_first", now, send, "Claude's login on the server has run out: agents that use Claude "
                       "are stuck. Open the 'Sign in to Claude again' card on your phone." + tail, did, "outage")
        elif now - _num(o.get("tg_first"), now) >= OUTAGE_AGAIN_S:
            _send_once(o, "tg_again", now, send, "Still signed out of Claude on the server (2 h). Open the 'Sign in "
                       "to Claude again' card on your phone." + tail, did, "outage again")
    else:
        left = ref - now
        if left <= CARD_AT_S and not st.get("card"):
            st["card"] = file_card(store, "warning", state, ref); did.append(f"warning card {st['card']}")
        for at in sorted(TG_AT_S):                        # the nearest threshold first; one text per beat
            k = f"tg_{at // 3600}h"
            if left <= at and not st.get(k):
                _send_once(st, k, now, send, f"Claude's login on the server runs out {local_when(ref)}. Sign in "
                           "again from the 'Sign in to Claude again' card on your phone." + tail, did, f"{at // 3600}h")
                if st.get(k):
                    for bigger in (a for a in TG_AT_S if a > at):
                        st.setdefault(f"tg_{bigger // 3600}h", "skipped")   # a later text covers an earlier one
                break
    save_state(st)
    return did


def main():
    try:
        did = tick()
    except Exception as e:  # noqa: BLE001 — a beat never crashes the supervisor loop
        print(f"[auth_watch] {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    for d in did:
        print(f"[auth_watch] {d}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
