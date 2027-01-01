"""The supervisor's process table, built from Settings. Nothing here spawns."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .settings import Settings


@dataclass
class ProcEntry:
    name: str
    kind: str                     # "service" (long-running, restarted) | "beat" (interval one-shot)
    argv: list
    cwd: str
    env: dict = field(default_factory=dict)
    port: Optional[int] = None
    interval: Optional[int] = None
    enabled: bool = True
    note: str = ""
    env_file: Optional[str] = None   # KEY=VALUE file read at EVERY start (edits apply on the next restart)


_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def gateway_env_path(st: Settings) -> Path:
    """<data dir>/config/watch-gateway.env: the gateway's own environment (its arm flags), KEY=VALUE lines.
    The supervisor reads it and hands it to the gateway at every start, so a relaunch can never drop them (gm
    msg_6d923726: the 11-14 cutover relaunched the gateway without MENU_SUBMIT_ARMED and single-option card
    answers ran dry). No file = the gateway's code defaults. See docs/INSTALL.md "Gateway arm flags"."""
    return Path(st.data_dir) / "config" / "watch-gateway.env"


def load_env_file(path, warn=None) -> tuple:
    """(status, {KEY: VALUE}): status "absent" | "unreadable" | "empty" (no valid KEY=VALUE line) | "ok".
    KEY=VALUE lines (# comments, blank lines and an `export ` prefix allowed; one pair of matching quotes
    around a value is removed). A line with a NUL byte is dropped: an environment cannot carry one, and
    passing it on would stop the gateway from starting. A line that is not KEY=VALUE is skipped and `warn`
    (a callable taking one string) is told its line NUMBER only: the file may hold a value that must never
    reach a log, so no warning repeats any of the line's text. Lines are split on "\n" only (not
    str.splitlines, which also splits on \x1c-\x1e, \x85, \u2028, \u2029 and would truncate a value
    and drift the line numbers)."""
    try:
        text = Path(path).read_text()
    except FileNotFoundError:
        return "absent", {}
    except (OSError, UnicodeDecodeError):
        return "unreadable", {}
    out = {}
    for n, raw in enumerate(text.split("\n"), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "\0" in line:
            if warn:
                warn(f"{path} line {n}: carries a NUL byte, skipped")
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if not sep or not _ENV_KEY.fullmatch(key):
            if warn:
                warn(f"{path} line {n}: not a KEY=VALUE line, skipped")
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        out[key] = val
    return ("ok" if out else "empty"), out


def read_env_file(path, warn=None) -> dict:
    """The KEY=VALUE pairs of load_env_file; {} for a missing, unreadable or empty file (doctor says which).
    `warn` receives one line per skipped line (its number, never its text)."""
    return load_env_file(path, warn)[1]


def arturo_native_env_path(st: Settings) -> Path:
    """<data dir>/config/arturo-native.env: the native voice service's own KEY=VALUE environment, read at every start
    (like watch-gateway.env). No file = run.sh's defaults."""
    return Path(st.data_dir) / "config" / "arturo-native.env"


def _watch_host(host: str) -> str:
    return "127.0.0.1" if host in ("", "0.0.0.0", "::") else host


def build_process_table(st: Settings) -> list:
    table = _services_and_beats(st)
    # The down alarm watches every enabled service with a port (scripts/service_watch.py).
    hosts = {"gateway": st.gateway_host, "api": st.api_host, "dashboard": st.dashboard_host}
    watched = [f"{e.name}={_watch_host(hosts.get(e.name, '127.0.0.1'))}:{e.port}"
               for e in table if e.kind == "service" and e.enabled and e.port]
    table.append(ProcEntry("service_watch", "beat",
                           [st.python_bin(), str(st.repo_root / "scripts" / "service_watch.py"),
                            "--alarm-to", st.service_watch_alarm_to,
                            "--down-after", str(st.service_watch_down_after),
                            *[x for w in watched for x in ("--svc", w)]], str(st.repo_root),
                           interval=60, enabled=st.service_watch_enabled,
                           note="down alarm: mail + one card when a service's port is down 10+ min ([service_watch])"))
    return table


def _services_and_beats(st: Settings) -> list:
    root = st.repo_root
    py = st.python_bin()
    cwd = str(root)
    beat_on = st.beat_enabled
    ndir = Path(os.path.expanduser(st.arturo_native_dir)) if st.arturo_native_dir else root
    return [
        ProcEntry("gateway", "service", [py, str(root / "scripts" / "watch_gateway.py")], cwd,
                  env_file=str(gateway_env_path(st)),
                  port=st.gateway_port, note="approvals/inject gateway (scripts/watch_gateway.py)"),
        ProcEntry("api", "service", ["node", str(root / "api" / "dist" / "server.js")], cwd,
                  port=st.api_port, note="express API (api/dist/server.js)"),
        ProcEntry("dashboard", "service", ["node", str(root / "dashboard-proxy.js")], cwd,
                  port=st.dashboard_port, note="static dashboard + /api proxy + terminal ws"),
        ProcEntry("arturo", "service", ["bash", str(root / "services" / "arturo" / "run.sh")], cwd,
                  port=st.arturo_port, enabled=st.arturo_enabled,
                  note="voice brain (optional; [arturo] enabled)"),
        # Native GPT-Live voice (the app's Call button). Before 2027-01-01 it ran in a hand-made tmux pane, so a box
        # crash left it down for three days. run.sh refuses every call unless ARTURO_NATIVE_GPTLIVE=1.
        ProcEntry("arturo_native", "service", ["bash", str(ndir / "services" / "arturo" / "native" / "run.sh")],
                  str(ndir), env={"ARTURO_NATIVE_GPTLIVE": "1", "ARTURO_NATIVE_PORT": str(st.arturo_native_port)},
                  env_file=str(arturo_native_env_path(st)), port=st.arturo_native_port,
                  enabled=st.arturo_enabled and st.arturo_native_enabled,
                  note="native voice, GPT-Live (optional; [arturo] native_enabled, native_dir, native_port)"),
        # Working/idle/streaming truth for every seat: ONE daemon reads the seats' pipe-pane
        # rings + /proc and writes the status snapshot the agents page and the router read.
        ProcEntry("telemetryd", "service", [py, "-m", "lineage_daemon.telemetryd"], cwd,
                  enabled=st.telemetry_enabled, note="telemetry daemon (agents page working/idle, [telemetry] enabled)"),
        ProcEntry("bus_beat", "beat", [py, str(root / "scripts" / "lineage_daemon" / "bus_beat.py")], cwd,
                  interval=st.bus_beat_interval, enabled=beat_on, note="event-bus drain"),
        ProcEntry("boundary_delivery", "beat",
                  [py, str(root / "scripts" / "lineage_daemon" / "boundary_delivery.py")], cwd,
                  env={"BOUNDARY_DELIVER_ARMED": "1"},
                  interval=st.bus_beat_interval, enabled=beat_on and st.boundary_delivery_armed,
                  note="turn-boundary delivery (armed)"),
        ProcEntry("cron_beat", "beat", [py, str(root / "scripts" / "lineage_daemon" / "cron_beat.py")], cwd,
                  interval=st.cron_beat_interval, enabled=beat_on, note="blue-green rotation beat"),
        ProcEntry("router", "beat", [py, str(root / "scripts" / "message-router.py"), "--cron"], cwd,
                  interval=st.router_interval, enabled=st.router_enabled, note="msg_store delivery backstop"),
        # An ANSWERED card reaches its seat through this beat (verified inject into the seat's
        # live pane + durable msg_store row + watchdog); the reference install ran it from a
        # per-minute crontab and the supervisor had no equivalent (B1 finding 6). EXPIRE_PENDING=0:
        # cards never expire on their own (operator ruling).
        ProcEntry("approval_resume", "beat", [py, str(root / "scripts" / "approval_resume.py")], cwd,
                  env={"EXPIRE_PENDING": "0"}, interval=60, note="deliver answered approvals to their seat"),
        # The host's Claude login: a quiet "Sign in to Claude again" card 72 h before it runs out (Telegram at 24 h
        # and 2 h), an outage card when it has run out. Does nothing on a host with no Claude login.
        ProcEntry("auth_watch", "beat", [py, str(root / "scripts" / "auth_watch.py")], cwd,
                  interval=120, note="Claude login expiry watch (sign in again from the phone)"),
        ProcEntry("db_checkpoint", "beat", [py, str(root / "scripts" / "db_checkpoint.py")], cwd,
                  interval=st.db_checkpoint_interval, enabled=st.db_checkpoint_enabled,
                  note="SQLite WAL checkpoint under the data dir ([db_checkpoint]; default on, every 5 min)"),
        # An in-agent menu (Claude's AskUserQuestion widget) becomes a decision card on the
        # approvals surface; the operator's answer is driven back into the pane.
        ProcEntry("red_alert_watch", "beat",
                  [py, str(root / "scripts" / "red_alert_watch.py")], cwd,
                  interval=60, enabled=st.red_alert_watch_enabled,
                  note="RED ALERT classify + local report + card; report-only by default; structured auto-file if token file present"),
        ProcEntry("menu_bridge", "beat", [py, str(root / "scripts" / "menu_bridge.py"), "--cron"], cwd,
                  interval=60, enabled=st.menu_bridge_enabled, note="in-agent menus -> decision cards ([menus] bridge_enabled)"),
        # Identity store: when the cutover is armed, the database is the identity truth and the
        # regenerator daemon rewrites registry.json / agent-sessions.json from it after every
        # write. Boot recovery used to be the only thing that started it, once, so a crash froze
        # every reader's view of the fleet. `start-if-armed` is a no-op when the daemon is already
        # running or the store is not armed.
        ProcEntry("identity_regenerator", "beat",
                  [py, "-m", "scripts.identity_store.regenerator", "start-if-armed"], cwd,
                  interval=60, note="keep the identity projection daemon running (no-op unless armed)"),
        # Telegram channel plugin: inbound long-poll -> gm inbox, cards -> phone with buttons.
        # Off unless [plugins.telegram] enabled = true AND TELEGRAM_BOT_TOKEN is in the env.
        ProcEntry("telegram", "service", [py, str(root / "plugins" / "telegram" / "router.py")], cwd,
                  enabled=st.telegram_enabled, note="phone chat channel for gm ([plugins.telegram] enabled; token from TELEGRAM_BOT_TOKEN)"),
        # Grok Bot webhook: one POST to the bot app's https webhook when its agent has new mail (ids +
        # count only). Off unless [plugins.grok_bot] enabled = true; URL + key in <data>/state/grok-bot-webhook.env.
        ProcEntry("grok_bot_webhook", "service",
                  [py, str(root / "plugins" / "grok_bot" / "webhook.py"),
                   *(["--alarm-to", st.grok_bot_alarm_to] if st.grok_bot_alarm_to else []),
                   *[x for ag in st.grok_bot_agents for x in ("--agent", ag)]], cwd,
                  enabled=st.grok_bot_enabled, note="new-mail webhook for an outside Grok Bot ([plugins.grok_bot] enabled)"),
    ]


def render_table(table: list) -> str:
    rows = [("NAME", "KIND", "ENABLED", "PORT/INTERVAL", "COMMAND")]
    for e in table:
        when = f":{e.port}" if e.kind == "service" else f"every {e.interval}s"
        rows.append((e.name, e.kind, "yes" if e.enabled else "no", when, " ".join(e.argv)))
    widths = [max(len(r[i]) for r in rows) for i in range(4)]
    out = []
    for r in rows:
        out.append("  ".join(r[i].ljust(widths[i]) for i in range(4)) + "  " + r[4])
    return "\n".join(out)
