"""Tolerant config view for the CLI.

services/config.py is the LOUD loader every service uses (raises on a missing
required key). The CLI needs a tolerant view of the same file — `doctor` must be
able to say WHICH keys are missing, and `init` must run before the file exists —
so this module parses the TOML with defaults and exposes `missing_required()`
with the same required-key list services/config.py enforces.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib  # type: ignore

# Mirrors the _require() calls in services/config.py and api/src/lib/config.ts.
REQUIRED_KEYS = (
    ("data", "dir"),
    ("gateway", "host"),
    ("gateway", "port"),
    ("dashboard", "host"),
    ("dashboard", "port"),
    ("notify", "channel"),
    ("runtimes", "enabled"),
)

DEFAULT_DATA_DIR = "~/.orchestra"
DEFAULT_RUNTIME_DIR = "~/runtime"   # the non-synced sentinel dir the beat scripts read


@dataclass
class Settings:
    repo_root: Path
    config_path: Path
    config_exists: bool
    raw: dict = field(default_factory=dict)
    data_dir: Path = Path(DEFAULT_DATA_DIR)
    gateway_host: str = "127.0.0.1"
    gateway_port: int = 8890
    api_host: str = "127.0.0.1"
    api_port: int = 8888
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8891
    arturo_enabled: bool = True
    arturo_local_stt: bool = False        # item C: opt-in local speech-to-text (faster-whisper) for web dictation
    telemetry_enabled: bool = True
    menu_bridge_enabled: bool = True
    telegram_enabled: bool = False
    grok_bot_enabled: bool = False
    grok_bot_agent: str = "grok-bot"
    grok_bot_agents: list = field(default_factory=lambda: ["grok-bot"])
    grok_bot_alarm_to: str = ""
    arturo_port: int = 5071
    # Arturo's native voice service (services/arturo/native, GPT-Live): optional, off unless [arturo] native_enabled.
    # native_dir "" = this checkout; a live install may pin a worktree there.
    arturo_native_enabled: bool = False
    arturo_native_port: int = 5076
    arturo_native_dir: str = ""
    # [service_watch]: mail alarm_to + one card when a service's port is down down_after_seconds (default off).
    service_watch_enabled: bool = False
    service_watch_alarm_to: str = "gm"
    service_watch_down_after: int = 600
    arturo_brain: str = "auto"          # auto | api | runtime (track T2)
    arturo_runtime_model: str = ""      # optional model flag for the runtime brain
    notify_channel: str = "none"
    runtimes_enabled: list = field(default_factory=lambda: ["claude", "gemini", "codex", "grok"])
    beat_enabled: bool = True
    bus_beat_interval: int = 60
    cron_beat_interval: int = 900
    rotation_experimental_runtimes: list = field(default_factory=list)
    boundary_delivery_armed: bool = True
    router_enabled: bool = True
    router_interval: int = 60
    # [red_alert] watch_enabled: classify + local report + card (default on, report-only)
    red_alert_watch_enabled: bool = True
    # [red_alert] repair_enabled: allow automatic pane repairs (default off = report-only)
    red_alert_repair_enabled: bool = False
    # [github_issues] repo: owner/name for Create-issue button (default public OrchestraOS repo)
    github_issues_repo: str = "Tulum-DAO/orchestraos"
    # [seats] nice: the CPU priority seats start at (scripts/seat_nice.sh validates it; 0 = off)
    seat_nice: str = "10"
    # [db_checkpoint] WAL checkpoint beat (default on, every 5 minutes)
    db_checkpoint_enabled: bool = True
    db_checkpoint_interval: int = 300
    runtime_dir: Path = Path(DEFAULT_RUNTIME_DIR)
    # The ONE tenant every message is written under and read by (see message_tenant_from()).
    message_tenant: str = "operator"

    @property
    def token_file(self) -> Path:
        return self.data_dir / "state" / "watch-gateway-token"

    @property
    def venv_dir(self) -> Path:
        return self.repo_root / ".venv"

    def python_bin(self) -> str:
        cand = self.venv_dir / "bin" / "python"
        return str(cand) if cand.exists() else sys.executable or "python3"


def repo_root_from_env() -> Path:
    env = os.environ.get("ORCHESTRA_ROOT")
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parent.parent


def config_path_for(repo_root: Path) -> Path:
    env = os.environ.get("ORCHESTRA_CONFIG")
    return Path(env) if env else repo_root / "orchestra.toml"


def read_toml(path: Path) -> dict:
    with path.open("rb") as f:
        return tomllib.load(f)


def missing_required(raw: dict) -> list[str]:
    out = []
    for keys in REQUIRED_KEYS:
        cur = raw
        ok = True
        for k in keys:
            if not isinstance(cur, dict) or k not in cur:
                ok = False
                break
            cur = cur[k]
        if not ok or cur == "" or cur == []:
            out.append(".".join(keys))
    return out


def _get(raw: dict, section: str, key: str, default):
    sec = raw.get(section) or {}
    val = sec.get(key, default) if isinstance(sec, dict) else default
    return default if val in ("", None) else val


def resolve_data_dir(raw: dict | None, explicit: "Path | str | None" = None) -> Path:
    """Precedence: explicit flag > $ORCHESTRA_DIR > [data] dir in orchestra.toml > ~/.orchestra.
    The env step is what lets a second install (a proof worktree, a container, a test) run on a
    host that already has an OrchestraOS config without touching the operator's data dir."""
    env = os.environ.get("ORCHESTRA_DIR", "").strip()
    if explicit not in (None, "", "."):
        return Path(os.path.expanduser(str(explicit)))
    if env:
        return Path(os.path.expanduser(env))
    return _configured_data_dir(raw)


def _configured_data_dir(raw: dict | None) -> Path:
    """[data] dir in orchestra.toml, else DEFAULT_DATA_DIR. No env involved."""
    cfg = str(_get(raw or {}, "data", "dir", "") or "").strip()
    return Path(os.path.expanduser(cfg if cfg not in ("", ".") else DEFAULT_DATA_DIR))


def data_dir(include_env: bool = True) -> Path:
    """The install's DATA dir: the ONE default every script and service falls back to (data-dir
    sweep S5). Same order as resolve_data_dir: $ORCHESTRA_DIR, then $ORCH_DIR (DEPRECATED alias,
    to be dropped in a later release), then [data] dir in orchestra.toml, then DEFAULT_DATA_DIR.
    Read on every call, so a later env change or a test's monkeypatch is honoured.

    include_env=False skips both env steps: the dir this checkout is CONFIGURED for, whatever the
    process env says. Safety fences use it to name the real install a test must never touch."""
    if include_env:
        env = (os.environ.get("ORCHESTRA_DIR", "").strip()
               or os.environ.get("ORCH_DIR", "").strip())
        if env:
            return Path(os.path.expanduser(env))
    cfg = config_path_for(repo_root_from_env())
    try:
        raw = read_toml(cfg) if cfg.is_file() else {}
    except (OSError, ValueError):
        raw = {}                  # an unreadable toml is `orchestra doctor`'s to report, not a default's
    return _configured_data_dir(raw)


DEFAULT_NTFY_BASE = "http://localhost:9080"


def ntfy_base() -> str:
    """Where approval pushes are POSTed: $NTFY_BASE, then [notify] ntfy_base in orchestra.toml, then
    DEFAULT_NTFY_BASE. An ntfy bound only to a private interface (a tailnet address, say) refuses
    localhost, and before this key the only way to say so was an env var every caller had to carry.
    Read on every call; a trailing slash is dropped so f"{base}/{topic}" stays one slash."""
    env = os.environ.get("NTFY_BASE", "").strip()
    if env:
        return env.rstrip("/")
    cfg = config_path_for(repo_root_from_env())
    try:
        raw = read_toml(cfg) if cfg.is_file() else {}
    except (OSError, ValueError):
        raw = {}
    val = _get(raw, "notify", "ntfy_base", DEFAULT_NTFY_BASE)
    return (val if isinstance(val, str) else DEFAULT_NTFY_BASE).strip().rstrip("/") or DEFAULT_NTFY_BASE


PROTECTED_ENV = "ORCHESTRA_TEST_PROTECTED_DIRS"


class RealDataDirWrite(RuntimeError):
    """A test tried to write into an install's real data dir (see guard_test_write)."""


def protected_data_dirs() -> list[str]:
    """The data dirs a test run must never write. The repo-root conftest records them when the run
    starts, BEFORE it points the run at a temp dir, in $ORCHESTRA_TEST_PROTECTED_DIRS. Without it
    (a test run from somewhere else): this checkout's configured dir and the default."""
    rec = os.environ.get(PROTECTED_ENV, "")
    dirs = [d for d in rec.split(os.pathsep) if d] if rec else [
        str(data_dir(include_env=False)), os.path.expanduser(DEFAULT_DATA_DIR)]
    return sorted({os.path.realpath(d) for d in dirs})


def guard_test_write(path, what: str) -> None:
    """Under pytest, refuse to WRITE `what` at `path` when it is inside a real data dir (registry,
    tasks.db, the identity DB, agent state, locks). A test that forgot to isolate its data dir then
    fails loudly, naming the store, instead of writing an operator's install (2026-10-10: the suite
    put test seats and state files into a real install). Outside pytest this does nothing."""
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return
    target = os.path.realpath(str(path))
    for root in protected_data_dirs():
        if target == root or target.startswith(root.rstrip(os.sep) + os.sep):
            raise RealDataDirWrite(
                f"refusing to write {what} at {target} from a test: it is inside the real data dir {root}. "
                f"Point ORCHESTRA_DIR (or the store's path argument) at a temp dir; the repo-root conftest "
                f"does that for every test unless the test overrides it.")


def _grok_bot_agents(sec: dict) -> list:
    """[plugins.grok_bot] agents = [...] (one doorbell process, one URL + key per seat), else the single agent."""
    agents = sec.get("agents")
    if isinstance(agents, list):
        out = [str(a).strip() for a in agents if str(a).strip()]
        if out:
            return list(dict.fromkeys(out))
    return [str(sec.get("agent") or "grok-bot")]


def load_settings(repo_root: Path | None = None, config_path: Path | None = None) -> Settings:
    repo_root = Path(repo_root or repo_root_from_env()).resolve()
    config_path = Path(config_path or config_path_for(repo_root))
    raw: dict = {}
    exists = config_path.exists()
    if exists:
        try:
            raw = read_toml(config_path)
        except Exception:  # noqa: BLE001 — doctor reports it; never crash the CLI
            raw = {}
    rot = raw.get("rotation") or {}
    st = Settings(
        repo_root=repo_root,
        config_path=config_path,
        config_exists=exists,
        raw=raw,
        data_dir=resolve_data_dir(raw),
        gateway_host=str(_get(raw, "gateway", "host", "127.0.0.1")),
        gateway_port=int(_get(raw, "gateway", "port", 8890)),
        api_host=str(_get(raw, "api", "host", "127.0.0.1")),
        api_port=int(_get(raw, "api", "port", 8888)),
        dashboard_host=str(_get(raw, "dashboard", "host", "127.0.0.1")),
        dashboard_port=int(_get(raw, "dashboard", "port", 8891)),
        arturo_enabled=bool(_get(raw, "arturo", "enabled", True)),
        arturo_local_stt=bool(_get(raw, "arturo", "local_stt", False)),
        telemetry_enabled=bool(_get(raw, "telemetry", "enabled", True)),
        menu_bridge_enabled=bool(_get(raw, "menus", "bridge_enabled", True)),
        telegram_enabled=bool(((raw.get("plugins") or {}).get("telegram") or {}).get("enabled", False)),
        grok_bot_enabled=bool(((raw.get("plugins") or {}).get("grok_bot") or {}).get("enabled", False)),
        grok_bot_agent=str(((raw.get("plugins") or {}).get("grok_bot") or {}).get("agent") or "grok-bot"),
        grok_bot_agents=_grok_bot_agents((raw.get("plugins") or {}).get("grok_bot") or {}),
        grok_bot_alarm_to=str(((raw.get("plugins") or {}).get("grok_bot") or {}).get("alarm_to") or ""),
        arturo_port=int(_get(raw, "arturo", "port", 5071)),
        arturo_native_enabled=bool(_get(raw, "arturo", "native_enabled", False)),
        arturo_native_port=int(_get(raw, "arturo", "native_port", 5076)),
        arturo_native_dir=str(_get(raw, "arturo", "native_dir", "") or ""),
        service_watch_enabled=bool(_get(raw, "service_watch", "enabled", False)),
        service_watch_alarm_to=str(_get(raw, "service_watch", "alarm_to", "gm") or "gm"),
        service_watch_down_after=int(_get(raw, "service_watch", "down_after_seconds", 600)),
        arturo_brain=str(_get(raw, "arturo", "brain", "auto")),
        arturo_runtime_model=str(_get(raw, "arturo", "runtime_model", "")),
        notify_channel=str(_get(raw, "notify", "channel", "none")),
        runtimes_enabled=list(_get(raw, "runtimes", "enabled", ["claude", "gemini", "codex", "grok"])),
        beat_enabled=bool(rot.get("beat_enabled", True)),
        bus_beat_interval=int(rot.get("bus_beat_interval_seconds", 60)),
        cron_beat_interval=int(rot.get("cron_beat_interval_seconds", 900)),
        rotation_experimental_runtimes=[str(x).strip().lower() for x in (rot.get("experimental_runtimes") or [])],
        boundary_delivery_armed=bool(rot.get("boundary_delivery_armed", True)),
        router_enabled=bool(_get(raw, "router", "enabled", True)),
        router_interval=int(_get(raw, "router", "interval_seconds", 60)),
        red_alert_watch_enabled=bool(_get(raw, "red_alert", "watch_enabled", True)),
        red_alert_repair_enabled=bool(_get(raw, "red_alert", "repair_enabled", False)),
        github_issues_repo=str(_get(raw, "github_issues", "repo", "Tulum-DAO/orchestraos") or "Tulum-DAO/orchestraos"),
        seat_nice=str(_get(raw, "seats", "nice", 10)),
        db_checkpoint_enabled=bool(_get(raw, "db_checkpoint", "enabled", True)),
        db_checkpoint_interval=int(_get(raw, "db_checkpoint", "interval_seconds", 300)),
        runtime_dir=Path(os.path.expanduser(str(rot.get("runtime_dir", DEFAULT_RUNTIME_DIR)))),
        message_tenant=message_tenant_from(raw),
    )
    return st


def message_tenant_from(raw: dict | None) -> str:
    """The tenant every message is written under.

    Precedence: $ORCHESTRA_TENANT > [messages] tenant > [operator] id > "operator".
    One value for writers AND readers: a reader filtering a tenant no writer uses hides mail
    (2026-11-27: seven messages stranded, one for 36 h, between "operator" and "shaw")."""
    env = os.environ.get("ORCHESTRA_TENANT", "").strip()
    if env:
        return env
    raw = raw or {}
    for section, key in (("messages", "tenant"), ("operator", "id")):
        v = str(_get(raw, section, key, "") or "").strip()
        if v:
            return v
    return "operator"


def message_also_read_from(raw: dict | None) -> list:
    """Other tenant names that are the SAME owner as the message tenant (an install that renamed
    itself, or two trees sharing one bus): readers read them too. Explicit only, never inferred.
    $ORCHESTRA_TENANT_ALSO_READ (comma list) > [messages] also_read (list)."""
    env = os.environ.get("ORCHESTRA_TENANT_ALSO_READ")
    if env is not None:
        vals = env.split(",")
    else:
        vals = _get(raw or {}, "messages", "also_read", []) or []
        if isinstance(vals, str):
            vals = [vals]
    out = []
    for v in vals:
        v = str(v).strip()
        if v and v not in out:
            out.append(v)
    return out


MESSAGE_PRIORITIES = ("low", "medium", "high", "critical")


def message_default_priority_from(raw: dict | None) -> str:
    """The priority `msg_store.py send` gives a message sent with no --priority.

    Precedence: $ORCHESTRA_MSG_DEFAULT_PRIORITY > [messages] default_priority > "medium". A value that is
    not one of MESSAGE_PRIORITIES is ignored (the next source decides), so a typo never writes a
    priority the inbox cannot order. Low and medium mail can wait for the recipient's next turn; an
    install that wants every unflagged send delivered at once sets "high"."""
    env = os.environ.get("ORCHESTRA_MSG_DEFAULT_PRIORITY", "").strip().lower()
    if env in MESSAGE_PRIORITIES:
        return env
    v = str(_get(raw or {}, "messages", "default_priority", "") or "").strip().lower()
    return v if v in MESSAGE_PRIORITIES else "medium"


def message_default_priority(repo_root: Path | None = None, config_path: Path | None = None) -> str:
    """message_default_priority_from this install's orchestra.toml ALONE (as message_tenancy): an
    unreadable config resolves from the environment, then "medium"."""
    root = Path(repo_root or repo_root_from_env()).resolve()
    path = Path(config_path or config_path_for(root))
    raw: dict = {}
    try:
        if path.exists():
            raw = read_toml(path)
    except Exception:  # noqa: BLE001 - never stop mail over a config parse error
        raw = {}
    return message_default_priority_from(raw)


def message_tenancy(repo_root: Path | None = None, config_path: Path | None = None) -> tuple:
    """(tenant, read_tenants) for this install, read from orchestra.toml ALONE, so an unrelated bad
    setting (a non-numeric port) can never change who owns a message. read_tenants = the tenant
    first, then also_read. An unreadable config resolves from the environment, then "operator"."""
    root = Path(repo_root or repo_root_from_env()).resolve()
    path = Path(config_path or config_path_for(root))
    raw: dict = {}
    try:
        if path.exists():
            raw = read_toml(path)
    except Exception:  # noqa: BLE001 - never stop mail over a config parse error
        raw = {}
    tenant = message_tenant_from(raw)
    reads = [tenant] + [t for t in message_also_read_from(raw) if t != tenant]
    return tenant, reads


def _connectable(host: str) -> str:
    """A host a local client can dial: a wildcard (or empty) bind means loopback."""
    if host in ("", "0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    # an IPv6 literal needs brackets in a URL: http://[::1]:8888, not http://::1:8888
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


# Variables that identify the agent-CLI SESSION that ran `orchestra` (an AI agent running the
# install playbook), never configuration. Inherited by the supervisor, they reach every seat when it
# starts the tmux server: each seat's `claude` then believes it is nested inside that session and
# carries its messaging token (a credential). A denylist, not a CLAUDE_* prefix: CLAUDE_CONFIG_DIR,
# the Bedrock/Vertex switches and ANTHROPIC_API_KEY are the operator's own settings. Kept equal to
# INSTALLER_SESSION_ENV array at the top of spawn-agent.sh by orchestra_cli/tests/test_settings.py.
# CLAUDE_EFFORT is the installer session's effort; the CODEX_SANDBOX* flags would make a seat
# believe it is sandboxed; GEMINI_CLI marks a Gemini CLI session.
INSTALLER_SESSION_ENV = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_SSE_PORT",
    "CLAUDE_PID",
    "CLAUDE_EFFORT",
    "CODEX_SANDBOX",
    "CODEX_SANDBOX_NETWORK_DISABLED",
    "CODEX_THREAD_ID",
    "GEMINI_CLI",
)


def _with_user_bins(path: str) -> str:
    """PATH with the per-user CLI dirs appended when missing: ~/.local/bin (claude, and grok's link)
    and the Grok installer's ~/.grok/bin when it exists. The caller's order is kept; the systemd
    unit gets the same dirs from install_unit.build_path. Without this, a CLI the API or a seat
    must find (`which grok`, `grok models`) was invisible when the shell's PATH lacked them."""
    home = os.path.expanduser("~")
    parts = [p for p in (path or "").split(os.pathsep) if p]
    for d in (os.path.join(home, ".local", "bin"), os.path.join(home, ".grok", "bin")):
        if d not in parts and (d.endswith(os.path.join(".local", "bin")) or os.path.isdir(d)):
            parts.append(d)
    return os.pathsep.join(parts)


def child_env(st: Settings, base: dict | None = None) -> dict:
    """The environment every supervised process (and every beat) receives.

    Mirrors scripts/orchestra-env.sh, plus the code-vs-data split: ORCHESTRA_DIR is
    the DATA dir (state/, logs/, registry.json), ORCHESTRA_ROOT is the checkout, and
    PYTHONPATH makes the checkout importable regardless of where the data lives.
    Secrets are never read from the toml (bot tokens etc. come from the caller's env).
    """
    env = dict(os.environ if base is None else base)
    for k in INSTALLER_SESSION_ENV:
        env.pop(k, None)
    # Lethal trifecta: never put a GitHub token (or the reporter token-file path) in
    # seat / supervised-process env. The reporter reads its own 0600 token file.
    for k in (
        "GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_PAT", "GH_PAT",
        "ORCHESTRA_GITHUB_TOKEN", "ORCHESTRA_GITHUB_REPORTER_TOKEN", "GITHUB_REPORTER_TOKEN",
        "ORCHESTRA_GITHUB_REPORTER_TOKEN_FILE",
    ):
        env.pop(k, None)
    data = str(st.data_dir)
    root = str(st.repo_root)
    py_path = [root, str(st.repo_root / "scripts")]
    if env.get("PYTHONPATH"):
        py_path.append(env["PYTHONPATH"])
    gateway_url = f"http://{st.gateway_host}:{st.gateway_port}"
    env.update({
        "ORCHESTRA_CONFIG": str(st.config_path),
        "ORCHESTRA_DIR": data,
        "ORCH_DIR": data,   # older name read by scripts/watch_gateway.py + scripts/agent-status.py
        "ORCHESTRA_ROOT": root,
        "ORCHESTRA_SCRIPTS_DIR": str(st.repo_root / "scripts"),
        # telemetryd's hot snapshot (status.json) + the api's reader: under the DATA dir, so
        # two installs on one host never overwrite each other's ~/.orchestra/realtime
        "ORCHESTRA_REALTIME_DIR": str(st.data_dir / "realtime"),
        # blue-green: Claude on by default; Gemini/Codex only when the operator opts in
        "ORCHESTRA_ROTATION_EXPERIMENTAL_RUNTIMES": ",".join(st.rotation_experimental_runtimes),
        "PYTHONPATH": os.pathsep.join(py_path),
        "PATH": _with_user_bins(env.get("PATH", "")),
        "ORCHESTRA_GATEWAY_HOST": st.gateway_host,
        "ORCHESTRA_GATEWAY_PORT": str(st.gateway_port),
        "WATCH_GATEWAY_HOST": st.gateway_host,
        "WATCH_GATEWAY_PORT": str(st.gateway_port),
        "WATCH_GATEWAY_URL": gateway_url,
        # #84: the Node voice proxy (api/src/routes/voice-live.ts) dials this; derive it from the
        # same host/port so a default install's WebSocket bridge reaches the gateway.
        "WATCH_GATEWAY_WS_URL": f"ws://{st.gateway_host}:{st.gateway_port}",
        "WATCH_GATEWAY_TOKEN_FILE": str(st.token_file),
        # The gateway's loopback client URL for the API (watch_gateway.py API_URL: /upload,
        # red-alert forwarding). Without it a changed [api] port was ignored and the gateway
        # posted to whatever else owned 8888. A wildcard bind is not a connectable address.
        "ORCH_API_URL": f"http://{_connectable(st.api_host)}:{st.api_port}",
        "ORCHESTRA_API_HOST": st.api_host,
        "ORCHESTRA_API_PORT": str(st.api_port),
        "PORT": str(st.api_port),
        "ORCHESTRA_DASHBOARD_HOST": st.dashboard_host,
        "ORCHESTRA_DASHBOARD_PORT": str(st.dashboard_port),
        "ORCHESTRA_ARTURO_PORT": str(st.arturo_port),
        "ORCHESTRA_ARTURO_BRAIN": st.arturo_brain,
        "ORCHESTRA_ARTURO_RUNTIME_MODEL": st.arturo_runtime_model,
        "ORCHESTRA_RUNTIMES_ENABLED": ",".join(st.runtimes_enabled),
        "ORCHESTRA_NOTIFY_CHANNEL": st.notify_channel,
        "ORCH_RUNTIME_DIR": str(st.runtime_dir),
        "ORCHESTRA_SEAT_NICE": st.seat_nice,
        "ORCH_EVENT_STREAM_DIR": str(st.data_dir / "state" / "event-stream"),
        "ORCH_BUS_CURSOR": str(st.data_dir / "state" / "bus-cursor.json"),
        "ORCH_WAKE_COOLDOWN": str(st.data_dir / "state" / "wake-cooldown.json"),
        "BOUNDARY_DELIVER_ARMED": "1" if (st.beat_enabled and st.boundary_delivery_armed) else "0",
    })
    # The https address devices use to reach the gateway ([gateway] public_url), for Arturo's in-chat
    # pairing; the operator's own ORCHESTRA_PUBLIC_URL wins (scripts/public_url.py order).
    public_url = str(_get(st.raw, "gateway", "public_url", "") or "").strip()
    if public_url and not env.get("ORCHESTRA_PUBLIC_URL"):
        env["ORCHESTRA_PUBLIC_URL"] = public_url
    venv_bin = st.venv_dir / "bin"
    if venv_bin.exists():
        env["PATH"] = str(venv_bin) + os.pathsep + env.get("PATH", "")
        env["VIRTUAL_ENV"] = str(st.venv_dir)
    return env


def assistant_name() -> str:
    """What the assistant is called on this install, for CLI output: the name saved by the dashboard
    (services/arturo/assistant_name.py owns the file and its rules), else "Arturo". The id stays "arturo"."""
    try:
        from services.arturo import assistant_name as _an
        return _an.AssistantNameStore(data_dir() / "state/assistant-name.json",
                                      data_dir() / "state/assistant-name.log").name()
    except Exception:  # noqa: BLE001 - output only: never fail a command over the name
        return "Arturo"
