"""Grok Bot webhook: tell an outside bot app that its mailbox has new mail (plugins/grok_bot/README.md).

Not a chat channel: it never sends or reads message text, so it is not in plugins.KNOWN (which
`configured_channel` picks gm's chat channel from). It is listed in plugins.NOTIFIERS for its
`orchestra doctor` row. Off unless [plugins.grok_bot] enabled = true; the URL and key live in
<data dir>/state/grok-bot-webhook.env (mode 600), never in orchestra.toml.
"""
from __future__ import annotations

import os
from typing import Optional

DEFAULT_AGENT = "grok-bot"


def _section(raw: Optional[dict]) -> dict:
    return ((raw or {}).get("plugins") or {}).get("grok_bot") or {}


def is_enabled(raw: Optional[dict]) -> bool:
    return bool(_section(raw).get("enabled", False))


def agent(raw: Optional[dict]) -> str:
    return str(_section(raw).get("agent") or DEFAULT_AGENT)


def agents(raw: Optional[dict]) -> list:
    """The seats the doorbell rings for: [plugins.grok_bot] agents = [...], else the single agent."""
    from orchestra_cli.settings import _grok_bot_agents
    return _grok_bot_agents(_section(raw))


def _env_path(raw: Optional[dict], seat: Optional[str] = None) -> str:
    """The seat's credentials file, as the doorbell resolves it (webhook.paths): one seat = grok-bot-webhook.env."""
    from orchestra_cli.settings import resolve_data_dir
    from .webhook import env_stem
    seats = agents(raw)
    state = os.path.join(str(resolve_data_dir(raw or {})), "state")
    return os.path.join(state, f"{env_stem(state, seat or seats[0], len(seats) == 1)}-webhook.env")


def status(raw: Optional[dict]) -> dict:
    """One `orchestra doctor` row. Disabled is INFO, never a failure."""
    if not is_enabled(raw):
        return {"ok": True, "level": "INFO", "detail": "disabled ([plugins.grok_bot] enabled = false)",
                "fix": None}
    seats = agents(raw)
    if len(seats) > 1:
        rows = [(seat, _seat_status(raw, seat)) for seat in seats]
        bad = [(seat, r) for seat, r in rows if not r["ok"]]
        if bad:
            seat, r = bad[0]
            return {**r, "detail": f"{seat}: {r['detail']}" + (f" (+{len(bad) - 1} more seat(s))" if len(bad) > 1 else "")}
        return {"ok": True, "level": "OK", "detail": f"posts to an https webhook when any of {', '.join(seats)} has new mail",
                "fix": None}
    return _seat_status(raw, seats[0])


def _seat_status(raw: Optional[dict], seat: str) -> dict:
    from .webhook import loose_permissions, read_env, webhook_config
    path = _env_path(raw, seat)
    where = "<data dir>/state/" + os.path.basename(path)
    if loose_permissions(path):
        return {"ok": False, "level": "WARN", "detail": f"{where} is readable by others; nothing is posted",
                "fix": f"chmod 600 {where}"}
    env = read_env(path)
    if webhook_config(env) is None:
        url = (env.get("GROKBOT_WEBHOOK_URL") or "").strip()
        why = ("its URL is not https" if url and url != "REPLACE_ME" and not url.startswith("https://")
               else "no webhook URL and key set yet")
        return {"ok": False, "level": "WARN", "detail": f"enabled for {seat}, but {why}; nothing is posted",
                "fix": f"set the webhook URL and key your bot app gives you in {where} (mode 600)"}
    return {"ok": True, "level": "OK", "detail": f"posts to an https webhook when {seat} has new mail",
            "fix": None}
