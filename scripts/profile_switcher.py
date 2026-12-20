"""profile_switcher.py — auto-switch algorithm for Claude Code "profiles".

Ported from hamed-elfayome/Claude-Usage-Tracker (MenuBarManager.swift
checkAutoSwitchIfNeeded / switchToNextProfile, and TerminalLauncherService's
use of CLAUDE_CONFIG_DIR as the per-profile login boundary). Claude Code
keeps exactly ONE login per CLAUDE_CONFIG_DIR, so a "profile" here is just a
config directory plus bookkeeping about when it was last seen exhausted.

INERT BY DEFAULT: every function in this module only reads/writes its own
JSON state file (state/claude_profiles.json) and its own log file
(logs/profile-switcher.log) under the given orchestra_dir. Nothing here
touches ~/.claude, ~/.claude.json, environment variables of the running
process, spawn-agent.sh, or any other live file. `env_for_active()` is the
only function a caller is meant to consume, and even that just RETURNS a
dict — it never calls os.environ or exec's anything.

FLEET SAFETY RULE: this module never alters a live process's auth. A later,
separately-gated spawn caller is responsible for applying
CLAUDE_CONFIG_DIR (from env_for_active) at spawn time only. Wiring this
into the live fleet is congruence-gated and out of scope for this module.

ACCOUNT POOL (usage meter step 2). The registry is the same state file; an account is a profile
with "enrolled": true (missing or false = not enrolled). Its id is the account's plain label, the
one usage_meter.account_label(config_dir) gives, so usage rows, status-line snapshots and the pool
name one account alike. A PER-SEAT cross-account switch is decided ONLY by handover_account(), which
is called at a lineage handover. (The fleet-wide login is a separate path: limit_switch, run by
limit_watch --auto-switch, moves the shared login on its own when the current account hits a limit.)
handover_account() produces a per-seat switch only when ALL of these hold:
    two or more enrolled accounts            (enrolled=1 -> "single-account": INERT BY CONSTRUCTION)
    the caller is at a handover              (never mid-work)
    the seat is idle                         (never a kill, never a busy pane)
    [accounts] terms_ack = true in orchestra.toml   (TERMS: refused until the operator has read them)
    the current account is at/over a switch threshold, and another enrolled account has fresh,
    known readings under its switch thresholds (unknown or stale is never "has room").
check_auto_switch() (pane-text exhaustion) no longer moves "active": it records the exhaustion and
defers the switch to the next handover. env_for_active() returns nothing unless the same pool and
terms gates hold.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import sys
# The ONE data-dir default is orchestra_cli.settings.data_dir (data-dir sweep S5); orchestra_cli
# lives in this file's checkout, appended (never prepended) so nothing already on the path is shadowed.
if os.path.dirname(os.path.dirname(os.path.abspath(__file__))) not in sys.path:
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from orchestra_cli.settings import data_dir as _data_dir  # noqa: E402

DEFAULT_ORCHESTRA_DIR = os.environ.get("ORCHESTRA_DIR") or str(_data_dir())


def _state_path(orchestra_dir: str) -> str:
    return os.path.join(orchestra_dir, "state", "claude_profiles.json")


def _log_path(orchestra_dir: str) -> str:
    return os.path.join(orchestra_dir, "logs", "profile-switcher.log")


def load_state(orchestra_dir: str) -> dict:
    path = _state_path(orchestra_dir)
    if not os.path.exists(path):
        return {"enabled": False, "active": None, "profiles": []}
    with open(path, "r") as f:
        return json.load(f)


def save_state(orchestra_dir: str, state: dict) -> None:
    path = _state_path(orchestra_dir)
    dir_ = os.path.dirname(path)
    os.makedirs(dir_, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dir_, prefix=".claude_profiles.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _find_profile(state: dict, profile_id):
    for p in state.get("profiles", []):
        if p["id"] == profile_id:
            return p
    return None


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


def is_exhausted(profile: dict, now: datetime) -> bool:
    eu = profile.get("exhausted_until")
    if eu is None:
        return False
    return now < _parse_iso(eu)


def mark_exhausted(orchestra_dir: str, profile_id: str, reset_at_iso, now: datetime) -> dict:
    state = load_state(orchestra_dir)
    p = _find_profile(state, profile_id)
    if p is None:
        return state
    if reset_at_iso is None:
        reset_at_iso = (now + timedelta(days=7)).isoformat()
    p["exhausted_until"] = reset_at_iso
    save_state(orchestra_dir, state)
    return state


def clear_if_recovered(orchestra_dir: str, now: datetime) -> dict:
    state = load_state(orchestra_dir)
    changed = False
    for p in state.get("profiles", []):
        eu = p.get("exhausted_until")
        if eu is not None and _parse_iso(eu) <= now:
            p["exhausted_until"] = None
            p["auto_switched"] = False
            changed = True
    if changed:
        save_state(orchestra_dir, state)
    return state


def next_available(state: dict, after_profile_id, now: datetime):
    profiles = state.get("profiles", [])
    n = len(profiles)
    if n < 2:
        return None
    ids = [p["id"] for p in profiles]
    try:
        idx = ids.index(after_profile_id)
    except ValueError:
        idx = -1
    for i in range(1, n + 1):
        cand = profiles[(idx + i) % n]
        if not is_exhausted(cand, now):
            return cand
    return None


def _log(orchestra_dir: str, decision: dict) -> None:
    path = _log_path(orchestra_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(decision) + "\n")


def check_auto_switch(orchestra_dir: str, current_profile_id: str, exhausted: bool, now: datetime, reset_at_iso=None,
                      config: dict | None = None) -> dict:
    """Pane-text exhaustion bookkeeping. Records that the current account is exhausted; the switch
    itself happens only at the seat's next lineage handover (handover_account), never here."""
    state = load_state(orchestra_dir)

    if not state.get("enabled"):
        decision = {"action": "noop", "reason": "disabled"}
        _log(orchestra_dir, decision)
        return decision

    if len(enrolled_accounts(state)) < 2:
        decision = {"action": "noop", "reason": "single-profile"}
        _log(orchestra_dir, decision)
        return decision

    if not pool_config(config)["terms_ack"]:
        decision = {"action": "noop", "reason": "terms-not-acknowledged"}
        _log(orchestra_dir, decision)
        return decision

    current = _find_profile(state, current_profile_id)
    if current is None:
        decision = {"action": "noop", "reason": "unknown-profile"}
        _log(orchestra_dir, decision)
        return decision

    if not exhausted:
        if current.get("auto_switched"):
            current["auto_switched"] = False
            save_state(orchestra_dir, state)
        decision = {"action": "noop", "reason": "not-exhausted"}
        _log(orchestra_dir, decision)
        return decision

    if current.get("auto_switched"):
        decision = {"action": "noop", "reason": "already-switched"}
        _log(orchestra_dir, decision)
        return decision

    mark_exhausted(orchestra_dir, current_profile_id, reset_at_iso, now)
    state = load_state(orchestra_dir)
    current = _find_profile(state, current_profile_id)
    current["auto_switched"] = True
    save_state(orchestra_dir, state)

    nxt = next_available({"profiles": enrolled_accounts(state)}, current_profile_id, now)
    if nxt is None:
        decision = {"action": "stay", "reason": "all-exhausted", "active": current_profile_id}
        _log(orchestra_dir, decision)
        return decision

    # Never a mid-work switch: "active" is not moved here. The next lineage handover decides.
    decision = {"action": "defer", "reason": "switch-at-handover-only", "from": current_profile_id,
                "candidate": nxt["id"]}
    _log(orchestra_dir, decision)
    return decision


def env_for_active(orchestra_dir: str, config: dict | None = None) -> dict:
    state = load_state(orchestra_dir)
    if not state.get("enabled") or not state.get("active"):
        return {}
    if len(enrolled_accounts(state)) < 2 or not pool_config(config)["terms_ack"]:
        return {}
    p = _find_profile({"profiles": enrolled_accounts(state)}, state["active"])
    if p is None:
        return {}
    return {"CLAUDE_CONFIG_DIR": p["config_dir"]}


# --- account pool -------------------------------------------------------
#
# The pool is N accounts from the start; today ONE is enrolled. Every switch path below goes
# through enrolled_accounts(), and a decision with action "switch" is built in exactly one place,
# _switch_decision(), which re-checks every gate itself.

DEFAULT_THRESHOLDS = {"warn": {"5h": 80.0, "weekly": 70.0}, "switch": {"5h": 85.0, "weekly": 80.0}}
_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def pool_config(config: dict | None = None) -> dict:
    """[accounts] in orchestra.toml: terms_ack (default False) and the four thresholds
    (warn_5h 80, warn_weekly 70, switch_5h 85, switch_weekly 80; percent of the window used).
    `config` is the parsed toml (tests pass it); None reads orchestra.toml now, never at import."""
    if config is None:
        try:
            from orchestra_cli.settings import config_path_for, read_toml, repo_root_from_env
            p = config_path_for(repo_root_from_env())
            config = read_toml(p) if p.is_file() else {}
        except Exception:  # noqa: BLE001 — no config = terms not acknowledged, defaults
            config = {}
    sec = config.get("accounts") if isinstance(config.get("accounts"), dict) else {}
    th = {"warn": dict(DEFAULT_THRESHOLDS["warn"]), "switch": dict(DEFAULT_THRESHOLDS["switch"])}
    for level in ("warn", "switch"):
        for win, key in (("5h", "5h"), ("weekly", "weekly")):
            v = sec.get(f"{level}_{key}")
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= 100:
                th[level][win] = float(v)
    return {"terms_ack": sec.get("terms_ack") is True, "thresholds": th}


def enrolled_accounts(state: dict, provider: str = "claude") -> list:
    """Profiles explicitly enrolled ("enrolled": true) for `provider` (claude when unset), with a
    plain label as id. Missing or false = not enrolled, so a registry nobody enrolled is empty."""
    out = []
    for p in state.get("profiles", []) or []:
        if not isinstance(p, dict) or p.get("enrolled") is not True:
            continue
        if (p.get("provider") or "claude") != provider:
            continue
        if not isinstance(p.get("id"), str) or not _LABEL_RE.match(p["id"]) or not p.get("config_dir"):
            continue
        out.append(p)
    return out


def _codex_email(home: str):
    import base64
    try:
        with open(os.path.join(os.path.expanduser(home), "auth.json")) as f:
            part = json.load(f)["tokens"]["id_token"].split(".")[1]
        email = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("email")
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None
    return email.lower() if isinstance(email, str) else None


def codex_login_home(profile: dict, fleet_home: str, orchestra_dir: str | None):
    """Where an enrolled Codex account's login is now: the fleet's ~/.codex or its vault slot
    (<orchestra>/state/account-vault/codex-<id>), by the e-mail claim; a profile without an e-mail
    keeps its registry dir."""
    email = profile.get("email")
    if not isinstance(email, str):
        return profile.get("config_dir")
    homes = [fleet_home]
    if orchestra_dir:
        homes.append(os.path.join(orchestra_dir, "state", "account-vault", f"codex-{profile['id']}"))
    return next((h for h in homes if _codex_email(h) == email.lower()), None)


def metering_targets(state: dict, orchestra_dir: str | None = None) -> list:
    """(provider, label, home) to meter: every enrolled claude and codex account; the default login
    of each provider when none is enrolled for it (~/.claude, $CODEX_HOME or ~/.codex).
    With orchestra_dir, a Claude account's home is the dir that holds its login NOW by the account
    switch's ledger (state/account_locations.json): after "Use this account for all agents" the fleet's
    ~/.claude holds the chosen account and the one it displaced is parked in its vault slot, so each
    account is metered with its own login, wherever that login is. No row = its registry dir."""
    led = {}
    if orchestra_dir is not None:
        try:
            import usage_meter as _um
        except ImportError:
            from scripts import usage_meter as _um
        led = _um.login_ledger(orchestra_dir)
    out = []
    for prov, default_home in (("claude", "~/.claude"),
                               ("codex", os.environ.get("CODEX_HOME") or "~/.codex")):
        accts = enrolled_accounts(state, prov)
        if accts:
            for a in accts:
                row = led.get(a["id"]) if prov == "claude" else None
                if isinstance(row, dict) and row.get("where") == "dead":
                    continue          # Claude signed it out and nobody has signed in since: no login to meter
                p = row.get("path") if isinstance(row, dict) else None
                home = os.path.dirname(p) if isinstance(p, str) and row.get("where") in ("shared", "seat", "vault") \
                    else a["config_dir"]
                if prov == "codex":
                    # a Codex login moves between ~/.codex and its vault slot (codex_account_switch): meter
                    # it where its id_token's e-mail says it is now; nowhere found = not metered
                    home = codex_login_home(a, default_home, orchestra_dir)
                    if home is None:
                        continue
                out.append((prov, a["id"], home))
        else:
            out.append((prov, "default", default_home))
    return out


def account_level(rows: list, account: str, thresholds: dict, provider: str = "claude") -> dict:
    """{level, windows} for one account from usage_meter rows. level: "switch" when any fresh window
    is at/over its switch threshold, else "warn" at/over warn, else "ok" when every window that has
    a threshold has a fresh known reading, else "unknown". Stale or missing is never "ok"."""
    windows = {}
    for r in rows or []:
        if not isinstance(r, dict) or r.get("provider") != provider or r.get("account") != account:
            continue
        used = r.get("used_pct")
        if isinstance(used, bool) or not isinstance(used, (int, float)) or r.get("stale") is not False:
            continue
        if r.get("window") in ("5h", "weekly"):
            windows[r["window"]] = float(used)
    level = "unknown"
    if any(windows.get(w, -1) >= thresholds["switch"][w] for w in ("5h", "weekly")):
        level = "switch"
    elif any(windows.get(w, -1) >= thresholds["warn"][w] for w in ("5h", "weekly")):
        level = "warn"
    elif all(w in windows for w in ("5h", "weekly")):
        level = "ok"
    return {"level": level, "windows": windows}


def pool_status(orchestra_dir: str, rows: list, config: dict | None = None) -> list:
    """Per enrolled account: label, level and readings, for a dashboard or a warning."""
    cfg = pool_config(config)
    state = load_state(orchestra_dir)
    return [dict(account=a["id"], **account_level(rows, a["id"], cfg["thresholds"]))
            for a in enrolled_accounts(state)]


def handover_account(orchestra_dir: str, current_account: str, rows: list, *, seat_idle: bool,
                     at_handover: bool, config: dict | None = None, fleet_dir: str = "~/.claude") -> dict:
    """Which account the SUCCESSOR of a lineage handover should run on. Called by the handover only.
    Returns {action: noop|stay|refuse|switch, reason, ...}; only "switch" carries an env."""
    state = load_state(orchestra_dir)
    enrolled = enrolled_accounts(state)
    if len(enrolled) < 2:                                   # inert by construction
        return _decide(orchestra_dir, {"action": "noop", "reason": "single-account"})
    if not at_handover:
        return _decide(orchestra_dir, {"action": "noop", "reason": "not-a-handover"})
    if not seat_idle:
        return _decide(orchestra_dir, {"action": "noop", "reason": "seat-busy"})
    cfg = pool_config(config)
    if not cfg["terms_ack"]:
        return _decide(orchestra_dir, {"action": "refuse", "reason": "terms-not-acknowledged"})
    if not state.get("enabled"):
        return _decide(orchestra_dir, {"action": "noop", "reason": "disabled"})
    th = cfg["thresholds"]
    cur = account_level(rows, current_account, th)
    if cur["level"] != "switch":
        return _decide(orchestra_dir, {"action": "stay", "reason": f"current-{cur['level']}",
                                       "account": current_account})
    best = None
    for a in enrolled:
        if a["id"] == current_account:
            continue
        lv = account_level(rows, a["id"], th)
        # room = BOTH windows fresh and known, both under switch; a stale or unknown window never
        # counts as room (a fresh 5 h of 82 says nothing about a stale weekly of 99)
        if lv["level"] not in ("ok", "warn") or not all(w in lv["windows"] for w in ("5h", "weekly")):
            continue
        score = max(lv["windows"].values())
        if best is None or score < best[0]:
            best = (score, a)
    if best is None:
        return _decide(orchestra_dir, {"action": "stay", "reason": "no-account-below-threshold",
                                       "account": current_account})
    gaps = provision_gaps(best[1]["config_dir"], fleet_dir)
    if gaps:
        return _decide(orchestra_dir, {"action": "refuse", "reason": "target-not-provisioned",
                                       "to": best[1]["id"], "missing": gaps})
    return _decide(orchestra_dir, _switch_decision(enrolled, cfg, current_account, best[1],
                                                   seat_idle=seat_idle, at_handover=at_handover,
                                                   fleet_dir=fleet_dir))


def _switch_decision(enrolled: list, cfg: dict, current: str, to: dict, *, seat_idle: bool,
                     at_handover: bool, fleet_dir: str = "~/.claude") -> dict:
    """The ONE place a switch decision is built. It re-checks every gate, so no future caller can
    reach a switch around them."""
    if len(enrolled) < 2 or not cfg.get("terms_ack") or not seat_idle or not at_handover \
            or to.get("enrolled") is not True or to.get("id") == current \
            or provision_gaps(to.get("config_dir") or "", fleet_dir):
        raise RuntimeError("account switch refused: a pool gate does not hold")
    return {"action": "switch", "reason": "current-over-threshold", "from": current, "to": to["id"],
            "env": {"CLAUDE_CONFIG_DIR": to["config_dir"]}}


# A seat runs with everything in its CLAUDE_CONFIG_DIR. A fresh ~/.claude-<label> holds only the
# login, so a seat switched there would lose the fleet's hooks (send guards, git guards, the status
# line that meters usage), skills, agents, commands and CLAUDE.md. Each of these that the fleet dir
# has must be present in the account dir AND be the same file (scripts/provision_account.sh
# symlinks them). .credentials.json and .claude.json are per account and never shared.
FLEET_REQUIRED = ("settings.json", "hooks", "skills", "agents", "commands", "CLAUDE.md")


def provision_gaps(config_dir: str, fleet_dir: str = "~/.claude") -> list:
    """The FLEET_REQUIRED entries the account dir lacks or holds a different copy of; [] = ready.
    An account dir that IS the fleet dir is ready by definition."""
    acct = os.path.realpath(os.path.expanduser(config_dir or ""))
    fleet = os.path.realpath(os.path.expanduser(fleet_dir))
    if not config_dir or not os.path.isdir(acct):
        return ["the config dir itself"]
    if acct == fleet:
        return []
    gaps = []
    for name in FLEET_REQUIRED:
        src = os.path.join(fleet, name)
        if not os.path.exists(src):
            continue                                  # the fleet has none: nothing to require
        dst = os.path.join(acct, name)
        if not os.path.exists(dst) or os.path.realpath(dst) != os.path.realpath(src):
            gaps.append(name)
    return gaps


def _decide(orchestra_dir: str, decision: dict) -> dict:
    try:
        _log(orchestra_dir, dict(decision, at=datetime.now().astimezone().isoformat(timespec="seconds")))
    except OSError:
        pass
    return decision


def claude_projects_roots(orchestra_dir: str | None = None) -> list:
    """Every Claude transcript root on this host: ~/.claude/projects (always, first, even if absent),
    then <config dir>/projects of $CLAUDE_CONFIG_DIR and of every enrolled account, deduplicated,
    existing only.
    Per-account config dirs split transcripts; a reader that must find any seat's transcript scans
    all of these, never just ~/.claude/projects."""
    home_root = os.path.expanduser("~/.claude/projects")
    roots = [os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "projects")]
    try:
        state = load_state(orchestra_dir or DEFAULT_ORCHESTRA_DIR)
    except (OSError, ValueError):
        state = {}
    roots += [os.path.join(os.path.expanduser(a["config_dir"]), "projects") for a in enrolled_accounts(state)]
    out, seen = [home_root], {os.path.realpath(home_root)}    # ~/.claude/projects: ALWAYS, first
    for r in roots:
        k = os.path.realpath(r)
        if k not in seen and os.path.isdir(r):
            seen.add(k)
            out.append(r)
    return out


# --- exhaustion text detection -----------------------------------------
#
# The recovery lines Claude Code prints when a limit is over ("Usage limit reset · continuing automatically").
_RESET_EVENT_RES = [
    re.compile(r"usage limit reset", re.I),
    re.compile(r"limit reset\s*·\s*continuing", re.I),
]


# limit_event.from_text is the ONE parser for limit banners (Claude, Codex, Grok); this wrapper
# keeps the old (exhausted, reset_at_iso) contract for its callers (green_quota). Progress readouts
# ("You've used 99% of your weekly limit · resets …") are not exhausted: Claude Code shows the reset
# countdown BEFORE the limit is hit, and treating that as a hit would false-switch accounts. Their
# reset clause is still returned so a caller can pre-plan.
def detect_exhaustion_text(pane_text: str):
    """Return (exhausted: bool, reset_at_iso: str|None)."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import limit_event
    text = pane_text or ""
    # Newest phrase wins: a "Usage limit reset" line AFTER the last banner means the limit is over, though the
    # banner is still in the scrollback (a stale line re-held the prewarm seam every beat). Recovery lines are
    # never events in limit_event, so only what follows the last one can still be a hit.
    after_reset = max((m.end() for r in _RESET_EVENT_RES for m in r.finditer(text)), default=0)
    ev = limit_event.from_text(text[after_reset:])
    epoch = ev.reset_at if ev is not None and ev.reset_at else limit_event.parse_reset(pane_text or "")
    reset_iso = datetime.fromtimestamp(epoch, ZoneInfo("UTC")).isoformat() if epoch else None
    return (ev is not None, reset_iso)


def main():
    parser = argparse.ArgumentParser(prog="profile_switcher")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("env")
    sub.add_parser("pool")
    check_p = sub.add_parser("check")
    check_p.add_argument("--profile", required=True)
    check_p.add_argument("--exhausted", action="store_true")
    check_p.add_argument("--reset-at", default=None)

    args = parser.parse_args()
    orchestra_dir = DEFAULT_ORCHESTRA_DIR

    if args.cmd == "status":
        print(json.dumps(load_state(orchestra_dir), indent=2))
    elif args.cmd == "pool":
        import usage_meter
        from pathlib import Path
        rows = usage_meter.usage_rows(Path(orchestra_dir), providers=["claude"])
        print(json.dumps({"config": pool_config(), "accounts": pool_status(orchestra_dir, rows)}, indent=2))
    elif args.cmd == "env":
        for k, v in env_for_active(orchestra_dir).items():
            print(f"{k}={v}")
    elif args.cmd == "check":
        now = datetime.utcnow()
        decision = check_auto_switch(orchestra_dir, args.profile, args.exhausted, now, args.reset_at)
        print(json.dumps(decision))


if __name__ == "__main__":
    main()
