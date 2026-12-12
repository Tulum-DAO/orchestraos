#!/usr/bin/env python3
"""
message-router.py — Deliver SQLite-queued inter-agent messages to idle tmux agents.

Rebuilt 2026-07-10 (predecessors: .old-apr21, .disabled — never ran in prod;
the April design injected into busy agents on critical priority, which can
clobber a human mid-composition. This one never does). Design goals, in order:

  1. NEVER inject into a busy agent (generating, or human mid-composition)
  2. NEVER lose a message (SQLite is source of truth; a message is only marked
     delivered after the injected text is verified visible in the pane)
  3. NEVER clobber the operator's typed-but-unsent input. Claude's ghost suggestions
     render dim (SGR ESC[2m); real typed text renders default. We capture with
     ANSI escapes (-e) and treat the input line as clear only if all visible
     text after the prompt is dim. Verified empirically on Claude Code 2.1.87
     (fleet is version-pinned for arrow-nav). Unknown render state == busy
     (fail safe: a queued message beats a clobbered prompt).

Run from cron every minute:
  * * * * * cd <checkout> && ORCHESTRA_DIR=<data dir> python3 scripts/message-router.py --cron >> <data dir>/logs/message-router.log 2>&1  (orchestra up runs this beat for you)
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
# The ONE data-dir default is orchestra_cli.settings.data_dir (data-dir sweep S5); orchestra_cli
# lives in this file's checkout, appended (never prepended) so nothing already on the path is shadowed.
if os.path.dirname(os.path.dirname(os.path.abspath(__file__))) not in sys.path:
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from orchestra_cli.settings import data_dir as _data_dir  # noqa: E402

ORCHESTRA_DIR = Path(os.environ.get("ORCHESTRA_DIR") or os.environ.get("ORCH_DIR") or str(_data_dir()))
# CODE lives in the checkout (this file's parent's parent), never in the data dir.
CODE_ROOT = Path(os.environ.get("ORCHESTRA_ROOT") or Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(CODE_ROOT))   # msg_store.py + scripts.identity_store are code, not data
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from msg_store import MessageStore  # noqa: E402


def _msg_store_cli() -> Path:
    """The msg_store.py a send runs and a "To reply:" line names: CODE_ROOT's, else this file's own checkout's.
    Send-time delivery and the down-page run this file inside the SENDER's process, and a sender started by an
    overlay cron carries ORCHESTRA_ROOT=<overlay>, a tree with no msg_store.py (gm msg_ccce6b41, 12-03)."""
    for root in (CODE_ROOT, Path(__file__).resolve().parent.parent):
        if (root / "msg_store.py").is_file():
            return root / "msg_store.py"
    return CODE_ROOT / "msg_store.py"


MSG_STORE_CLI = _msg_store_cli()
# G1/G3 charter predicate lives in ONE importable home (lane_charter) so the
# send side (gm's G3 leg-1) and this receipt side share the SAME rule — a
# hyphenated module name is why a second copy was the only alternative.
from lane_charter import charter_gate, load_charter  # noqa: E402,F401

REGISTRY = ORCHESTRA_DIR / "registry.json"
AGENT_SESSIONS = ORCHESTRA_DIR / "state" / "agent-sessions.json"
LOCKFILE = Path("/tmp/message-router.lock")
STALE_HOURS = 48          # pending older than this -> expired at startup
COOLDOWN_SECONDS = 60     # min gap between injections into the same agent
ATTACHED_IDLE_TTL = 600   # attached pane holds mail only while active within this
CLIENT_ACTIVE_TTL_S = 120  # an attached CLIENT counts as a present human only while its
                           # OWN #{client_activity} (its last input) is younger than this
                          # window; past it, deliver (fixed 2026-08-15: a mere
                          # attached client used to freeze mail FOREVER — a
                          # persistent terminal on gm/ob starved it for hours)
BREATHE_WINDOW_S = 120    # a NON-attached idle agent must be quiet this long before
                          # mail is injected. Was a hardcoded 600 (10 min) — the
                          # Stop-hook queue drain fires only on an END-OF-TURN event,
                          # so a genuinely idle agent (no new Stop) had delivery
                          # governed solely by THIS window; 10 min was the real
                          # idle-mail latency (2026-08-21, the operator). Set to 120 to match
                          # the drain hook's AGE_GATE_S so the two are coherent. Safe:
                          # COOLDOWN_SECONDS(60) + agent_is_idle + attached-hold are
                          # independent anti-clobber layers, so this alone never
                          # interrupts an active agent.
COOLDOWN_FILE = Path("/tmp/message-router-cooldowns.json")
ALERT_FILE = Path("/tmp/message-router-alerts.json")
# R2 (RCA gm-starvation 2026-08-16): hold observability — "held is never lost"
# must include "held is never silent". Every persistent-hold branch was an
# unlogged `continue`, so a 100% hold was indistinguishable from a quiet day.
# leg-4 latent defect (b): this lived in /tmp, so a reboot reset every escalation
# counter and the "escalation always terminates" guarantee silently voided. Durable
# now; load_holds() migrates in-flight counters from the legacy path exactly once
# (gm bind: the move must not lose counters — a row 3 escalations deep must not
# restart at zero and become immortal).
HOLD_FILE = ORCHESTRA_DIR / "state" / "message-router-holds.json"   # data dir, not the checkout
HOLD_FILE_LEGACY = Path("/tmp/message-router-holds.json")
HOLD_LOG_THROTTLE_S = 600     # log each (session|reason) hold at most once / 10min
HOLD_SLA_S = 900              # a row held past this escalates (guard-a, backstop)
HOLD_ESCALATE_REPEAT_S = 1800 # re-escalate a still-held row no more than this often
# DOWN-seat anchors + page throttle, persisted beside the holds.
DOWN_FILE = ORCHESTRA_DIR / "state" / "message-router-downs.json"

# --- DOWN seats --------------------------------------------------------------------------
# A seat whose agent CLI EXITS leaves a LIVE tmux pane at a shell prompt. agent_is_idle reads
# that as not-idle (no composer -> False, fail-safe), so the row was held every cycle, silently,
# for as long as nobody looked. The state detector already answers this case (state='stopped',
# "No claude process running"); the hold path just never asked. DOWN is NOT a hold reason: it
# is a PAGE, because nobody is coming to read the held mail.
DOWN_PAGE_REPEAT_S = 1800     # re-page a still-down seat no more than this often
# Fatigue control for the UNCONDITIONAL owner hop: the hop is never weakened (a dead agent
# cannot be detected at send time), so duplicate NOTIFICATION is suppressed instead, keyed to
# the CONDITION. Detection and the agent hop keep running at full rate.
OWNER_DEDUP_S = 6 * 3600      # an UNCHANGED condition re-notifies the owner no sooner than this
# A detector outage must NOT page every seat as DOWN (a paging storm trains everyone to ignore
# pages), but "the detector is broken" must not be silent either. After this many CONSECUTIVE
# cycles in which every probe errored, ONE page says the DOWN detector itself is blind.
DOWN_DETECTOR_BLIND_CYCLES = 5
DETECTOR_KEY = "_detector"   # bookkeeping row in down_state; '_' so it is never a seat
QUEUE_ALERT_AFTER_S = 3600      # alert on mail queued >1h (before 48h silent expiry)
QUEUE_ALERT_EVERY_S = 6 * 3600  # re-alert cadence per stuck message
# Per-runtime prompt signatures + runtime resolution live in ONE importable home
# (runtime_signatures) so the router idle-gate and spawn's ready-wait share the
# SAME table instead of each hardcoding a prompt char (R1, all-model-parity §4.2;
# same pattern as lane_charter). Behavior is unchanged: unknown runtime => claude,
# and the Gemini idle-gate stays dormant until the operator arms it.
from runtime_signatures import (  # noqa: E402
    PROMPT_CHAR,
    PROMPT_SIGNATURES,
    DEFAULT_RUNTIME,
    agent_runtime,
    declared_runtime,
    declared_runtime_disabled,
    gemini_idle_routing_armed,
    grok_composer_line_state,
)
# One warning per seat (not per cycle — the router is a fresh process every minute) when a row
# declares a runtime that has no prompt signature here. Keyed "<agent>=<value>" so a corrected
# value warns again if it is wrong again.
UNKNOWN_RUNTIME_WARNED = ORCHESTRA_DIR / "state" / "router-unknown-runtime-warned.json"


def _warn_unknown_runtime_once(agent_id: str, value: str) -> None:
    key = f"{agent_id}={value}"
    try:
        seen = json.loads(UNKNOWN_RUNTIME_WARNED.read_text())
        if not isinstance(seen, list):
            seen = []
    except (OSError, ValueError):
        seen = []
    if key in seen:
        return
    log(f"WARNING {agent_id}: registry runtime '{value}' has no prompt signature in this install; "
        f"judging its pane as before (claude, or inferred when ROUTER_GEMINI_IDLE_ARMED is set). "
        f"Known: {', '.join(sorted(PROMPT_SIGNATURES))}")
    try:
        UNKNOWN_RUNTIME_WARNED.parent.mkdir(parents=True, exist_ok=True)
        tmp = UNKNOWN_RUNTIME_WARNED.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(set(seen) | {key})))
        os.replace(tmp, UNKNOWN_RUNTIME_WARNED)
    except OSError:
        pass   # worst case the warning repeats; never block delivery on bookkeeping


#: Runtimes the router ALWAYS resolves, declared or not, armed or not. A grok seat must never
#: be judged by claude's prompt glyph (the Grok TUI in --minimal mode also draws a '❯'), so
#: an undeclared grok-* row resolves to grok and its own fail-closed gate (_grok_is_idle)
#: decides. Every non-grok row is unchanged.
ALWAYS_RESOLVED_RUNTIMES = frozenset({"grok"})


def routing_runtime(agent_id: str, meta: dict | None = None) -> str:
    """The runtime whose signature/idle gate the router applies to ``agent_id``
    (same name and shape as the live grok-phase1 router; DEC-1791656515249463).

    A row that DECLARES a runtime with a known signature (codex, gemini/agy, claude) is always
    judged by that runtime's signature, armed or not: a Codex '›' or agy '>' pane never shows
    Claude's '❯', so judging it by claude held its mail forever. Rows with no runtime field keep
    the historical rule exactly: claude, or the inferred runtime when ROUTER_GEMINI_IDLE_ARMED is
    set. ROUTER_DECLARED_RUNTIME_DISABLED turns declarations off (today's behaviour)."""
    if not declared_runtime_disabled():
        rt, unknown = declared_runtime(agent_id, meta)
        if rt is not None:
            return rt
        if unknown is not None:
            _warn_unknown_runtime_once(agent_id, unknown)
    rt = agent_runtime(agent_id, meta)
    if rt in ALWAYS_RESOLVED_RUNTIMES:
        return rt   # an undeclared grok-* row is judged by grok's own (holding) gate
    return rt if gemini_idle_routing_armed() else DEFAULT_RUNTIME


# Layer B (Bug 2, live-but-unreachable panes): 4-class classifier EXTENDING
# this idle-gate (gm ruling 3 — one place judges liveness, no parallel
# watchdog). SHADOW-ONLY in this build: would-clear jsonl, zero live actions.
import pane_reachability  # noqa: E402
import parked_resume  # noqa: E402
import pane_lock  # noqa: E402

#: Cross-process pane lock wait for a router delivery (pane_lock.py, gm msg_2291dee3). Short on
#: purpose: a pane another typer holds is HELD for the next tick (row stays pending) instead of
#: stretching this cron past its slot.
ROUTER_PANE_LOCK_WAIT_S = float(os.environ.get("ROUTER_PANE_LOCK_WAIT_S", "2.0"))
#: Whole-RUN budget for lock waits (codex r1: a per-injection wait still stacks across many panes).
#: Once a run is this old, a pane another typer holds is HELD immediately, no waiting at all.
ROUTER_RUN_LOCK_BUDGET_S = float(os.environ.get("ROUTER_RUN_LOCK_BUDGET_S", "40"))
_RUN_STARTED = time.monotonic()


# Sessions that are infrastructure, never message targets
INFRA = {"dashboard", "custom-llm", "api-server", "combo-proxy", "telegram-router"}

TG_TOKEN = None
TG_ID = None


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def log(msg):
    print(f"{now_iso()} [router] {msg}", flush=True)


def load_env_telegram():
    global TG_TOKEN, TG_ID
    env = ORCHESTRA_DIR / ".env.telegram"
    vals = {}
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip().strip("'\"")
    TG_TOKEN = vals.get("TELEGRAM_BOT_TOKEN", TG_TOKEN)
    # ORCHESTRA_TELEGRAM_CHAT_ID (env, then the file); the old name SHAW_TELEGRAM_ID is still read.
    TG_ID = (os.environ.get("ORCHESTRA_TELEGRAM_CHAT_ID") or vals.get("ORCHESTRA_TELEGRAM_CHAT_ID")
             or os.environ.get("SHAW_TELEGRAM_ID") or vals.get("SHAW_TELEGRAM_ID") or TG_ID)


def telegram(text):
    if not (TG_TOKEN and TG_ID):
        return
    subprocess.run(
        ["curl", "-s", "-X", "POST",
         f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
         "-d", f"chat_id={TG_ID}", "--data-urlencode", f"text={text}"],
        capture_output=True, timeout=15,
    )


def tmux(*args, timeout=10):
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=timeout)


# --- Escalation seam ------------------------------------------------------------------------
# WHO hears an alarm about a seat is answered by ONE implementation,
# scripts/identity_store/alarm_routing.escalation_targets; the router imports it and keeps NO
# local copy (a fallback that reads a different source is a second rule that disagrees).
# CONTRACT, asserted HERE at import by BINDING the call this router makes, rather than counting
# parameters (binding keeps passing when someone adds a defaulted argument):
#     escalation_targets(seat) -> list[str]   (OWNER_CHANNEL last, the seat never in it)
# An ABSENT module and a BROKEN contract are different states and never share a code path: the
# first is known with a defined behaviour, the second is a bug and must be loud.
#: The terminal hop: a CHANNEL sentinel rendered to Telegram, never a msg_store recipient.
OWNER_CHANNEL = "owner:tg"
_OI_IMPORT_ERROR = None
_OI_CONTRACT_ERROR = None
try:
    from scripts.identity_store.alarm_routing import (  # noqa: F401
        escalation_targets as _oi_escalation_targets)
except ImportError as _e:          # absent module ONLY — never a catch-all here
    _oi_escalation_targets = None
    _OI_IMPORT_ERROR = repr(_e)
else:
    try:
        import inspect as _inspect
        _inspect.signature(_oi_escalation_targets).bind("probe-seat")
    except TypeError as _e:
        _OI_CONTRACT_ERROR = (
            f"alarm_routing.escalation_targets does not accept the call this router makes, "
            f"escalation_targets(<seat>): {_e}")
    except (ValueError, AttributeError) as _e:
        _OI_CONTRACT_ERROR = f"could not verify the escalation contract: {_e!r}"


class EscalationSeamUnavailable(RuntimeError):
    """The one escalation implementation could not be IMPORTED — a known state. Callers page
    the owner channel naming it, and never guess a chain from a second rule."""


class EscalationSeamBroken(RuntimeError):
    """The seam imported but does not match the agreed contract — a BUG, deliberately a
    different exception from Unavailable so the two can never share a handler."""


def escalation_targets(seat: str) -> list[str]:
    """WHO to tell about `seat`, answered ONLY by alarm_routing.escalation_targets (DB-first:
    lineages.reports_to). The seam returns the finished list — agents first, the owner channel
    last, the named seat never present. NO broad except here: a contract error must be loud.
    Raises EscalationSeamUnavailable (absent) or EscalationSeamBroken (wrong shape); the caller
    pages the owner channel naming whichever it was. `seat` is dropped from the result
    regardless."""
    if _OI_CONTRACT_ERROR:
        raise EscalationSeamBroken(_OI_CONTRACT_ERROR)
    if _oi_escalation_targets is None:
        raise EscalationSeamUnavailable(
            f"scripts.identity_store.alarm_routing is not importable: {_OI_IMPORT_ERROR}")
    chain = _oi_escalation_targets(seat)
    if not isinstance(chain, list):
        # The RETURN TYPE is contract too; a signature cannot express it, so it is checked here.
        raise EscalationSeamBroken(
            f"alarm_routing.escalation_targets returned {type(chain).__name__}, expected list")
    return [t for t in chain if t != seat]


def _send_page(to: str, subject: str, body: str) -> None:
    """Deliver one page. OWNER_CHANNEL is a CHANNEL sentinel, not an agent id: it is rendered to
    Telegram, never written to msg_store as a recipient. Raises on a failed agent send so the
    caller can count a dead hop as one more reason to reach the owner."""
    if to == OWNER_CHANNEL:
        telegram(f"{subject}\n{body}")
        return
    r = subprocess.run([sys.executable, str(MSG_STORE_CLI), "send",
                        "--from", "message-router", "--to", to,
                        "--subject", subject, "--body", body],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError(f"msg_store send exited {r.returncode}: {(r.stderr or '').strip()[:200]}")


def live_sessions() -> set:
    r = tmux("list-sessions", "-F", "#{session_name}")
    if r.returncode != 0:
        return set()
    return {s for s in r.stdout.strip().split("\n") if s}


def session_info() -> dict:
    """Map session -> (attached_clients, seconds_since_activity)."""
    r = tmux("list-sessions", "-F", "#{session_name}|#{session_attached}|#{session_activity}")
    info = {}
    if r.returncode != 0:
        return info
    now = time.time()
    for line in r.stdout.strip().split("\n"):
        parts = line.split("|")
        if len(parts) == 3:
            try:
                info[parts[0]] = (int(parts[1]), now - int(parts[2]))
            except ValueError:
                pass
    return info


def hold_for_attached(attached: int, idle_secs: float,
                      ttl: int = ATTACHED_IDLE_TTL) -> bool:
    """True = hold delivery: a human is plausibly mid-conversation in an ATTACHED
    pane that was active within `ttl`. A persistently-attached-but-idle pane
    (idle >= ttl) is NO LONGER frozen forever — the freeze-forever behaviour
    starved gm/ob for hours (2026-08-15). Typed-composer / busy protection is
    separate (agent_is_idle), so delivering to an idle-past-ttl pane is safe."""
    return attached > 0 and idle_secs < ttl


def client_presence() -> dict:
    """session -> seconds since the NEWEST input from any client attached to it (one global
    `tmux list-clients` per cycle). Presence is per CLIENT input, not #{session_activity}:
    session activity also moves on the agent's OWN output, so a persistent viewer (a
    dashboard terminal's `tmux attach`) on a busy pane read as a human mid-conversation and
    froze that agent's mail. tmux updates client_activity only on that client's input, so a
    viewer that is not typing stops holding mail after CLIENT_ACTIVE_TTL_S."""
    r = tmux("list-clients", "-F", "#{client_session}|#{client_activity}")
    out = {}
    if r.returncode != 0:
        return out
    now = time.time()
    for line in (r.stdout or "").strip().split("\n"):
        name, _, act = line.rpartition("|")
        try:
            age = now - int(act)
        except ValueError:
            continue
        if name and (name not in out or age < out[name]):
            out[name] = age
    return out


def attached_presence_hold(client_age: dict, session: str, now: float):
    """The hold detail string when a client attached to `session` typed within
    CLIENT_ACTIVE_TTL_S (a human is plausibly mid-conversation), else None (deliver)."""
    age = client_age.get(session)
    if age is None or not hold_for_attached(1, age, ttl=CLIENT_ACTIVE_TTL_S):
        return None
    rel = time.strftime("%H:%M:%SZ", time.gmtime(now + CLIENT_ACTIVE_TTL_S - age))
    return f"attached client typed {int(age)}s ago (<{CLIENT_ACTIVE_TTL_S}s), releases ~{rel}"


def agent_tmux_session(agent_id: str) -> str:
    try:
        reg = json.loads(REGISTRY.read_text())
        return reg.get("agents", {}).get(agent_id, {}).get("tmux_session", agent_id)
    except (json.JSONDecodeError, OSError):
        return agent_id


# --- Lineage-aware delivery resolution ----------------------------------------
# (DEC-1786331161, spec .workspace/proposals/lineage-aware-routing-spec.md)
#
# Mail addressed to a lineage name (e.g. orchestraos-app-dev) must land in the
# CURRENT LIVE HEAD of that lineage, not the retired-but-alive predecessor pane.
# Resolution uses EXPLICIT pointers only (never name-stem heuristics — the
# DEC-1786280521 hazard): `succeeded_by` (retired member -> its successor) walked
# to the terminal member, with `lineage_root` as the no-pointer fallback.
#
# Liveness is tmux-AUTHORITATIVE (round-1 correction): state files LIE (a frozen
# scan can read `idle` 8h after a session died). `sessions` is the live tmux set
# computed in main(); the agent-state-truth state file stays advisory-only for the
# idle/busy refinement that agent_is_idle() re-derives downstream — never for
# liveness here. All non-delivery outcomes FAIL LOUD (log + reason), never a
# silent drop.


def load_agent_meta() -> dict:
    """agent-id -> session metadata (status, tmux_session, lineage_root, succeeded_by).

    Under the identity-store cutover the flat agent-sessions.json is a git-tracked
    PROJECTION that flaps on foreign-branch checkouts (~40 sessions, one shared tree),
    so a brand-new agent that IS correct in the DB can vanish from the flat file until
    the next projector pass. Resolve DB-FIRST then: union the DB-derived meta
    (source_records session docs, the flap-immune write-truth) DB-wins-per-key OVER the
    flat file, so a live agent never flaps unregistered and nothing the flat/live set
    knows is ever dropped (DEC-1788554471).

    INERT-safe: read the flat file as before, then a CHEAP INLINE flag/env probe FIRST
    (no import) — mirroring registry-update._cutover_registry_write. The DB resolver is
    imported ONLY on the armed path, so the flag-off path imports nothing new and opens
    no DB fd (byte-identical to the legacy behavior)."""
    try:
        flat = json.loads(AGENT_SESSIONS.read_text())
    except (json.JSONDecodeError, OSError):
        flat = {}
    orch = str(ORCHESTRA_DIR)
    if not (os.path.exists(os.path.join(orch, "state", "identity-store-cutover.flag"))
            or os.environ.get("IDENTITY_STORE_CUTOVER") == "1"):
        return flat
    # Armed path. Delivery-critical: ANY failure here (missing/broken resolver, an
    # unreadable DB) must DEGRADE to the flat file, never crash the router and starve
    # every agent's mail. The flat file is the same source the projector keeps fresh.
    try:
        from scripts.identity_store import resolver
        return resolver.load_meta_db_first(orch, flat)
    except Exception as e:  # noqa: BLE001 — fail-safe: flat is always a valid fallback
        sys.stderr.write(
            f"readers-db-first: DB-first meta resolution failed ({e!r}); falling back "
            f"to the flat agent-sessions.json (delivery continues)\n")
        return flat


def _known_agent(agent_id: str, meta: dict) -> bool:
    if agent_id in meta:
        return True
    try:
        reg = json.loads(REGISTRY.read_text())
        return agent_id in reg.get("agents", {})
    except (json.JSONDecodeError, OSError):
        return False


def _sess_of(agent_id: str, meta: dict) -> str:
    e = meta.get(agent_id)
    if e and e.get("tmux_session"):
        return e["tmux_session"]
    # Registry fallback mirrors the old agent_tmux_session() mapping for any agent
    # present in registry but not (yet) in agent-sessions.
    return agent_tmux_session(agent_id)


def _successor(entry: dict):
    """The explicit successor pointer, normalizing the two field names present in
    the data: `succeeded_by` (canonical) and `superseded_by` (legacy synonym —
    verified same semantic: 'my successor is X'). Explicit pointers only; NEVER a
    name-stem heuristic (the DEC-1786280521 hazard)."""
    if not entry:
        return None
    return entry.get("succeeded_by") or entry.get("superseded_by")


def _walk_succession(to_agent: str, meta: dict):
    """Walk the successor chain from to_agent to the terminal member. Cycle-guarded.
    Returns (terminal_agent, None) or (None, 'cycle-detected')."""
    seen = {to_agent}
    cur = to_agent
    while True:
        nxt = _successor(meta.get(cur) or {})
        if not nxt:
            return cur, None
        if nxt in seen:
            return None, "cycle-detected"
        seen.add(nxt)
        cur = nxt


def _canonical_session_for(root: str):
    """canonical.tmux_session for `root`, or None. Read-only, fail-soft.

    The authoritative answer to "which live session owns this lineage right now": the projection
    in agent-sessions.json is exactly what goes stale after a consolidation, and mid-swap this
    pointer legitimately names a `-gN` alias session rather than the bare root. Returns None on
    ANY doubt (no DB, no row, NULL, bad read) so the caller stays loud instead of guessing. Only
    the lineage FALLBACK path reads it; the `direct-live` hot path in resolve_delivery_target
    answers before this module touches sqlite."""
    return _canonical_for(root)[0]


def _canonical_for(root: str):
    """(canonical.tmux_session, canonical generation's session_id) for `root`; None for either on
    ANY doubt. ONE read-only connection, TWO reads, and the second is separately fail-soft ON
    PURPOSE: a JOIN would lose the pointer itself whenever `generations` is unreadable, and the
    pointer is the answer every branch depends on. A missing sid only ever means "cannot
    CONFIRM", which the caller treats as a hold, never as permission to guess."""
    try:
        c = sqlite3.connect(f"file:{_registry_db_path()}?mode=ro", uri=True, timeout=3)
    except Exception:  # noqa: BLE001 — unreadable identity store = no signal, never crash
        return (None, None)
    try:
        try:
            row = c.execute("SELECT tmux_session, generation_id FROM canonical WHERE root=?",
                            [root]).fetchone()
        except Exception:  # noqa: BLE001 — no canonical table / bad read = no pointer
            return (None, None)
        if not row:
            return (None, None)
        sess, gen_id = (row[0] or None), row[1]
        sid = None
        if gen_id is not None:
            try:
                g = c.execute("SELECT session_id FROM generations WHERE id=?", [gen_id]).fetchone()
                sid = (g[0] or None) if g else None
            except Exception:  # noqa: BLE001 — no generations table = cannot confirm, not crash
                sid = None
        return (sess, sid)
    finally:
        c.close()


# Statuses that mean "this member exists but its gate has NOT passed, so it does not own a lane".
# ONE object, shared by the lineage fallback and the charter gate's bootstrap exemption: two
# literal lists that must agree will drift. A member that is still spawning is ungated by
# definition; this can only make the router MORE conservative (an ungated member is excluded
# from candidacy, never delivered to).
_UNGATED_STATUSES = frozenset({"provisioning", "spawning"})


def _describe_topology(to_agent: str, sessions: set, meta: dict) -> str:
    """Name the topology an un-deliverable address actually SAW, for the operator alert. A warming
    successor during a normal rotation window is not a config fault, and an alert that cries
    breakage at routine events teaches its reader to ignore it. Pure and fail-soft: decoration on
    an alert must never be able to break the router."""
    try:
        entry = meta.get(to_agent) or {}
        root = entry.get("lineage_root") or to_agent
        live, warming = [], []
        for a, e in meta.items():
            if e.get("lineage_root") == root or a == root:
                sess = e.get("tmux_session", a)
                if sess not in sessions:
                    continue
                if (e.get("status") or "") in _UNGATED_STATUSES:
                    warming.append(f"{sess} [{e.get('status')}]")
                else:
                    live.append(sess)
        bits = [f"lineage {root}"]
        if warming:
            bits.append("a successor is still warming, not a config fault: " + ", ".join(warming))
        if live:
            bits.append(f"{len(live)} gated-live: " + ", ".join(sorted(live)))
        else:
            bits.append("0 gated-live")
        return "; ".join(bits)
    except Exception:  # noqa: BLE001 — alert decoration must never break delivery
        return "topology unavailable"


# Roots served through the canonical pointer because their own session doc names a dead session.
# Once per root and session per process: the swap's doc repoint is what should end these lines.
_STALE_ROOT_DOCS_SEEN: set = set()


def _note_stale_root_doc(root: str, canon_sess: str) -> None:
    """One stderr line per (root, session) per process. stderr, never stdout: the batch resolver
    CLI prints its JSON map on stdout. Never raises."""
    try:
        if (root, canon_sess) in _STALE_ROOT_DOCS_SEEN:
            return
        _STALE_ROOT_DOCS_SEEN.add((root, canon_sess))
        sys.stderr.write(f"{now_iso()} [router] STALE-ROOT-DOC {root}: own session doc names a dead "
                         f"session; resolved via canonical.tmux_session {canon_sess}\n")
    except Exception:  # noqa: BLE001 — observability must never break delivery
        pass


def _lineage_root_resolve(to_agent: str, entry: dict, sessions: set, meta: dict):
    """No usable succeeded_by target: fall back to members sharing lineage_root.

    Order: (1) the DB canonical pointer, over the UNFILTERED live set; (2) a DB-free filter that
    drops ungated (provisioning/spawning) members; (3) exactly one live candidate -> route
    (forwarded), preferring terminal (non-succeeded) members. Zero live -> no-live-head
    (retryable, log-only). Several and no pointer answer -> ambiguous-lineage (fail loud)."""
    root = entry.get("lineage_root")
    if not root:
        # A ROOT address (lineage_root=None names no root above it): the swap renames the green
        # `<root>-g<N>` session to the bare root and only THEN repoints canonical.tmux_session
        # (bg_complete._consolidate_green_to_bare), but the root's session doc in the DB keeps the
        # boot alias and wins in load_agent_meta, so its own session reads as dead. A LIVE pointer
        # is the owner. Anything else stays the silent retry it always was. Without this, every
        # promoted seat missed pushed approvals and mail until its next turn ended.
        canon_sess, _canon_sid = _canonical_for(to_agent)
        if canon_sess and canon_sess in sessions:
            _note_stale_root_doc(to_agent, canon_sess)
            return (canon_sess, None, "lineage-root-canonical")
        return (None, to_agent, "no-live-head")
    live_members = []
    for a, e in meta.items():
        # THE ROOT IS A MEMBER OF ITS OWN LINEAGE (`a == root`). Its entry carries
        # lineage_root=None (the field names the root you BELONG to), so a `lineage_root == root`
        # test alone excluded the root. After a consolidation renames the successor's session to
        # the bare root, an alias address then found ZERO live members: `no-live-head`, retried
        # forever and never alarmed.
        if e.get("lineage_root") == root or a == root:
            s = e.get("tmux_session", a)
            if s in sessions:
                live_members.append((a, s, e))
    if not live_members:
        # NOTHING of this lineage is live: retryable and log-only. A successor may still be
        # spawning, or the head may be on another machine.
        return (None, to_agent, "no-live-head")
    # THE POINTER IS CONSULTED FIRST, above the ungated filter. With the filter first, a lagging
    # projection (a promoted successor still projected as `provisioning`) would drop the
    # canonical session from the candidates and the mail would fall through to the retiring
    # predecessor. Canonical implies promoted (the swap repoints `canonical` and stamps
    # `promoted_at` in one transaction), so the pointer can never select an ungated member.
    canon_sess, canon_sid = _canonical_for(root)
    if canon_sess:
        # NAME FIRST: a tmux session name is 1:1 with a live session. Count DISTINCT live
        # sessions, never entries: a root entry plus a repointed alias entry naming one session
        # is ONE candidate.
        pick = {m[1] for m in live_members if m[1] == canon_sess}
        if len(pick) == 1:
            return (next(iter(pick)), to_agent, "lineage-root-canonical")
        if not pick:
            # The pointer is set but names no live session. Either (b) the successor was just
            # renamed to the bare root and the repoint has not landed yet, or (a) the successor
            # died and the live root is the RETIRING predecessor. Names cannot tell those apart;
            # IDENTITY can: confirm by the canonical generation's session_id, over LIVE
            # candidates only. A sid only ever CONFIRMS a DB fact; it never overrides one.
            carriers = ({m[1] for m in live_members
                         if (m[2].get("session_id") or "") == canon_sid} if canon_sid else set())
            if len(carriers) == 1:
                return (next(iter(carriers)), to_agent, "lineage-root-canonical-sid")
            if len(carriers) > 1:
                return (None, to_agent, "ambiguous-lineage")   # two live claimants of one sid
            # ZERO confirmed: HOLD, never fall through to member counting. With several live
            # sessions unconfirmed the truth is AMBIGUOUS; with one, the owner is DOWN.
            if len({m[1] for m in live_members}) > 1:
                return (None, to_agent, "ambiguous-lineage")
            return (None, to_agent, "canonical-not-live")
    # UNGATED MEMBERS ARE NOT CANDIDATES, and this filter is DELIBERATELY DB-FREE: a guard that
    # needs the DB is absent during exactly the incident where the DB is what is wrong. succeeded_by
    # is stamped BEFORE a successor's gate passes, so without this the `terminals` narrowing could
    # collapse to the ungated successor alone and deliver the lane's mail to an agent not yet
    # allowed to act on it.
    live_ok = [m for m in live_members if (m[2].get("status") or "") not in _UNGATED_STATUSES]
    if not live_ok:
        # Members are live but every one is still gated: nobody owns this lane. That is a STUCK
        # rotation, so it uses the reason that alarms after the grace, not the silent one.
        return (None, to_agent, "successor-ungated")
    terminals = [m for m in live_ok if not _successor(m[2])]
    cand = terminals if terminals else live_ok
    if len(cand) == 1:
        return (cand[0][1], to_agent, "lineage-root")
    # The pointer gave no usable answer (unreadable DB, no row, NULL). A tiebreak may resolve a
    # tie; it may NEVER invent a winner. Stay loud.
    return (None, to_agent, "ambiguous-lineage")


def resolve_delivery_target(to_agent: str, sessions: set, meta: dict):
    """Resolve an address to the live-head tmux session.

    Returns (session|None, forwarded_from|None, reason). session=None means DO
    NOT deliver (keep queued / alert per reason). forwarded_from is the ORIGINAL
    addressee (provenance), None on a direct (non-forwarded) delivery.
    """
    entry = meta.get(to_agent)
    if entry is None:
        if _known_agent(to_agent, meta):
            entry = {}  # known but no lineage metadata -> treat as a bare leaf
        else:
            return (None, None, "unknown-address")

    # Superseded member (has an explicit successor): follow the chain to the head.
    if _successor(entry):
        terminal, err = _walk_succession(to_agent, meta)
        if err:
            return (None, to_agent, err)
        # A PROVISIONING successor is NOT a live head (gm-gen13 mid-gate flag,
        # msg_060955a1). Protocol v2 sets succeeded_by BEFORE the successor's
        # gate, so following the breadcrumb unconditionally steered gm-bound
        # mail at an agent forbidden to act on it — rows marked acknowledged
        # while the lane's actual owner never saw them (delivered-but-unowned,
        # the silent-starvation shape). Until promotion flips the status, the
        # PREDECESSOR still owns the lane.
        if (meta.get(terminal) or {}).get("status") == "provisioning":
            own = _sess_of(to_agent, meta)
            if own in sessions:
                return (own, None, "direct-live")
            return (None, None, "successor-ungated")  # retryable: gate in progress
        tsess = _sess_of(terminal, meta)
        if tsess in sessions:
            return (tsess, to_agent, "succeeded-by-chain")
        # Head not live on this machine -> try root fallback, else no-live-head.
        return _lineage_root_resolve(to_agent, entry, sessions, meta)

    # Leaf / terminal member: direct delivery if its own session is live.
    tsess = _sess_of(to_agent, meta)
    if tsess in sessions:
        return (tsess, None, "direct-live")
    # Not live -> lineage-root fallback (a successor may carry the same root).
    return _lineage_root_resolve(to_agent, entry, sessions, meta)


def agent_for_session(session: str, meta: dict) -> str | None:
    """Reverse map a tmux session -> its agent-id (first match). Used for the
    self-forward guard (a head must not re-forward a reply to its own retired
    address back to itself)."""
    for a, e in meta.items():
        if e.get("tmux_session", a) == session:
            return a
    return None


# --- Idle detection -----------------------------------------------------------

def input_line_state(ansi_line: str, sig: dict | None = None) -> str:
    """Classify the prompt input line: 'empty', 'ghost', or 'typed'.

    Delegates to scripts/composer_state.classify_input_line — the ONE SGR-aware composer
    reader every consumer (agent-status, park-idle, watch_gateway, bg_beat, this router)
    shares, so ghost-text vs typed-text can never drift between them. Behaviour-identical to
    the inline walk this replaced (composer_state ports that walk verbatim)."""
    from scripts.composer_state import classify_input_line
    return classify_input_line(ansi_line, sig)[0]


def _detector_is_generating(session: str) -> bool:
    """Authoritative active-turn check via agent-status.py (the tiered,
    hook-anchored detector) — the idle ORACLE used to disambiguate a persistent
    /gsd todo panel (◼ rendered below the last turn-end marker post-turn) from a
    real in-progress turn. RCA gm-starvation-2026-08-16: the router's private
    pane-scrape heuristic treated any post-turn ◼ as active-turn and false-busied
    gm for 7h (starving both P0 respawn asks) while this detector said idle.

    True ONLY for working/thinking. Fail-safe: a detector error -> True (treat as
    busy/hold, never clobber on uncertainty) — R2 observability makes such a hold
    non-silent so it can't recur as a 7h black hole."""
    try:
        import importlib
        A = importlib.import_module("agent-status")
        st = A.get_agent_status(session)
        return isinstance(st, dict) and st.get("state") in ("working", "thinking")
    except Exception:
        return True   # fail toward hold; never clobber, and R2 logs it


# --- Tier-0 hook-state gate (Identity Layer v1 item d, gm spec 2026-09-15) ---
# state-event-hook.py writes state/agent-events/panes/<N>.json on every Claude
# lifecycle hook — push truth the TUI cannot mis-render. The router consults it
# BEFORE capture-pane: the capture heuristics treat any unrecognized render as
# busy, which dead-lettered gm's inbox for ~2h (03:10-05:00Z) while gm was
# demonstrably idle. Hook-less seats (gemini/codex) keep the capture path
# byte-identical.
HOOK_WORKING_TTL_S = 900          # working/waiting hook trusted this long;
                                  # older = hung tool / crashed seat -> capture


def _hook_working_ttl_s() -> float:
    """Effective TTL: env ROUTER_HOOK_WORKING_TTL_S overrides at USE time; the
    module constant is the shipped default and is never rewritten."""
    try:
        return float(os.environ.get("ROUTER_HOOK_WORKING_TTL_S",
                                    HOOK_WORKING_TTL_S))
    except (TypeError, ValueError):
        return float(HOOK_WORKING_TTL_S)


def _hook_events_dir() -> str:
    return os.environ.get("ORCH_EVENTS_DIR", str(ORCHESTRA_DIR / "state" / "agent-events" / "panes"))


def hook_state(session: str):
    """(state, ts) from the target pane's hook-event file, or None when the
    pane can't be resolved or no readable file exists (gemini/codex/no-hook
    seats -> caller falls back to capture-pane)."""
    try:
        r = tmux("display", "-p", "-t", session, "#{pane_id}")
        if r.returncode != 0:
            return None
        pane = (r.stdout or "").strip()
        if not pane.startswith("%"):
            return None
        path = os.path.join(_hook_events_dir(), pane.lstrip("%") + ".json")
        with open(path) as fh:
            d = json.load(fh)
        state, ts = d.get("state"), d.get("ts")
        if not state or not isinstance(ts, (int, float)):
            return None
        return state, float(ts)
    except Exception:  # noqa: BLE001 — unreadable/absent = no signal, never crash
        return None


def _hook_says_working_fresh(session: str) -> bool:
    """True iff the target's hook file asserts working/waiting within TTL —
    the dead-letter guard's question (a live busy seat, not a dead one)."""
    hs = hook_state(session)
    if not hs:
        return False
    state, ts = hs
    return (state in ("working", "waiting_permission")
            and (time.time() - ts) <= _hook_working_ttl_s())


def _grok_is_idle(session: str, sig: dict) -> bool:
    """Grok idle gate. HOLD-BY-DEFAULT; delivers only when ALL of:
      1. delivery is armed (env ROUTER_GROK_DELIVERY_ARMED=1 or ~/runtime sentinel),
      2. the grok composer signature is VERIFIED (runtime_signatures 'verified'),
      3. the seat's own events.jsonl says its last turn ENDED (grok_context),
      4. the live composer is an empty ❯ line with the grok footer under it.
         A ❯ that appears only in scrollback does not count.
    The pane's claude-era hook file is NOT consulted (a pane outlives its occupants).
    Any failure => False: the row stays pending and note_hold SLA-escalates it."""
    try:
        import grok_context
        ok, why = grok_context.router_idle(
            session, signature_verified=bool(sig.get("verified", False)))
    except Exception as e:  # noqa: BLE001 — a reader fault holds, never crashes the cycle
        ok, why = False, f"grok-reader-error:{type(e).__name__}"
    if not ok:
        return False
    ansi = tmux("capture-pane", "-t", session, "-e", "-p")
    if ansi.returncode != 0:
        return False
    return grok_composer_line_state(ansi.stdout, sig) == "empty"


def agent_is_idle(session: str, runtime: str = DEFAULT_RUNTIME) -> bool:
    """Idle = not generating, no human mid-composition, pane stable.

    `runtime` selects the per-runtime prompt signature (the operator apr_a72c10f8). It
    defaults to Claude, so every existing Claude call path is byte-identical.

    Tier-0 hook gate first (item d): a fresh hook file out-votes the capture
    heuristics in BOTH directions — hook idle needs only the typed-composer
    check (a human mid-composition is invisible to hooks); hook working/waiting
    within TTL is busy even when the pane renders a settled prompt. No file, or
    a stale working hook (hung tool), falls through to the capture path.

    Fail safe: anything unrecognized reads as busy (message stays queued).
    """
    sig = PROMPT_SIGNATURES.get(runtime, PROMPT_SIGNATURES[DEFAULT_RUNTIME])
    prompt_char = sig["prompt_char"]

    if runtime == "grok":
        return _grok_is_idle(session, sig)

    hs = hook_state(session)
    if hs is not None:
        h_state, h_ts = hs
        if h_state == "idle":
            ansi = tmux("capture-pane", "-t", session, "-e", "-p")
            if ansi.returncode != 0:
                return False
            prompt_lines = [l for l in ansi.stdout.split("\n") if prompt_char in l]
            if not prompt_lines:
                return False   # no composer visible -> can't prove it's empty
            if input_line_state(prompt_lines[-1], sig) == "typed":
                return False   # human mid-composition — never clobber
            return True
        if (h_state in ("working", "waiting_permission")
                and (time.time() - h_ts) <= _hook_working_ttl_s()):
            return False       # fresh push truth: mid-turn / blocked on dialog
        # stale working hook or other state -> capture-pane path below
    plain = tmux("capture-pane", "-t", session, "-p")
    if plain.returncode != 0:
        return False
    text = plain.stdout

    # Busy detection v4 (synced w/ dashboard/src/lib/agentActivity.ts):
    # tool lines ("⎿ Running… (4s · timeout 2m)") and timer text PERSIST in
    # scrollback after a turn ends — whole-capture matching made ready agents
    # read busy forever. Only count busy markers occurring AFTER the last
    # completed-turn marker ("✻ Worked/Brewed for Xs" — verbs rotate, match
    # shape). Spinners still self-replace, but scope them too for consistency.
    GLYPHS = "\u273b\u273d\u2722\u00b7\u2736\u2733\u273a*"
    ends = [mm.start() for mm in re.finditer(
        rf"[{GLYPHS}]\s+\w+(ed)?\s+for\s+\d+[hms]", text)]
    live = text[ends[-1]:] if ends else text

    GEMINI_BUSY_SPINNERS = ("⣾", "⣽", "⣻", "⣷", "⣯", "⣟", "⡿", "⢿")
    if ("esc to interrupt" in live
            or "esc to cancel" in live
            or "ctrl+b to run in background" in live
            or "Running…" in live
            or "Generating..." in live
            or "Generating…" in live
            or "Loading..." in live
            or "Loading…" in live
            or "Working..." in live
            or "Working…" in live
            or "Running command..." in live
            or any(s in live for s in GEMINI_BUSY_SPINNERS)):
        return False
    if re.search(rf"[{GLYPHS}]\s+\w+ing\b[^\n]{{0,80}}?(\.{{3}}|\u2026)\s*\(", live):
        return False
    if re.search(r"\w+ing\b[^\n]{0,80}?(\.{3}|\u2026)\s*\(\s*(thought for\s*)?\d+[hms]", live, re.IGNORECASE):
        return False
    # In-progress todo marker (◼): historically assumed to render only inside an
    # active turn — FALSE for a persistent /gsd todo panel, which keeps a ◼ below
    # the last turn-end marker post-turn (RCA gm-starvation-2026-08-16: 7h total
    # hold on gm, both P0 respawn asks starved). Consult the authoritative
    # detector: honor the ◼ as busy ONLY when it confirms a generating turn; a
    # bare ◼ while the detector reads idle is a stale panel, not an active turn.
    if re.search(r"^\s*\u25fc\s+\S", live, re.MULTILINE):
        if _detector_is_generating(session):
            return False
        # else: persistent panel, detector says idle -> fall through (not busy)

    # Classify the input prompt line from the ANSI capture
    ansi = tmux("capture-pane", "-t", session, "-e", "-p")
    if ansi.returncode != 0:
        return False
    # A runtime with an idle-footer signal (Gemini) must show it — a mid-turn
    # pane that lacks the footer reads busy even if momentarily stable. This is a
    # POSITIVE idle requirement, closing the "Processing…"-without-footer false-
    # idle. Claude's signature has no footer requirement (idle_footer_re=None) so
    # the Claude path is unaffected.
    footer_re = sig.get("idle_footer_re")
    if footer_re and not re.search(footer_re, ansi.stdout):
        return False  # runtime idle-footer absent => not a settled prompt
    if runtime == "gemini" and ("esc to cancel" in ansi.stdout or "esc to interrupt generation" in ansi.stdout):
        return False  # active turn footer present => generating/busy
    prompt_lines = [l for l in ansi.stdout.split("\n") if prompt_char in l]
    if not prompt_lines:
        return False  # no input prompt visible == not a ready TUI for this runtime
    if input_line_state(prompt_lines[-1], sig) == "typed":
        return False  # human mid-composition — never clobber

    # Pane must be stable (not mid-render / mid-output)
    time.sleep(2)
    plain2 = tmux("capture-pane", "-t", session, "-p")
    if plain2.returncode != 0 or plain2.stdout != text:
        return False

    return True


def reachability_probe(session: str, runtime: str, agent: str, msg_id: str):
    """Layer B (Bug 2): classify WHY a not-idle pane is holding mail — the
    live-but-unreachable classes (survey / permission prompt / stuck composer /
    AUQ-menu). SHADOW ONLY: logs a would-clear record to
    state/pane-reachability/would-clear-*.jsonl and changes NOTHING about
    delivery (the message stays pending exactly as before, so a future armed
    clear re-delivers by construction — pending mail is never dropped).
    Permission prompts route to ESCALATE, never auto-answer (fleet IRON RULE).
    Kill-switch: ~/runtime/PANE_REACHABILITY_DISABLED. A probe error must
    NEVER sink the delivery cycle — fail to None."""
    try:
        if pane_reachability.disabled():
            return None
        plain = tmux("capture-pane", "-t", session, "-p")
        if plain.returncode != 0:
            return None
        _, input_line, ok = pane_split(session, runtime)
        rec = pane_reachability.observe_hold(
            session=session, runtime=runtime, agent=agent, msg_id=msg_id,
            plain_capture=plain.stdout, input_line=input_line if ok else "")
        if rec:
            log(f"[pane-reachability-shadow] {session} :: {rec['cls']} — "
                f"WOULD {rec['action']} (msg {msg_id}, shadow held)")
        return rec
    except Exception:
        return None   # observability must never break delivery


# --- Deliver now (scripts/deliver_now.py) -----------------------------------------
# A person pressed "Deliver now" for this session (the gateway's POST /deliver-now wrote the
# waiver; agents never do). It waives only the SOFT gates below: cooldown, attached-active,
# breathe window, and a Claude turn in progress (Claude Code queues typed input mid-turn). The
# HARD gates stay: typed-but-unsent text, a permission prompt or any screen without an empty
# composer, a stranded paste chip, Codex/Grok mid-turn (inject() re-checks those itself).

def deliver_now_waiver(session: str):
    try:
        import deliver_now
        return deliver_now.active_waiver(ORCHESTRA_DIR, session)
    except Exception:  # noqa: BLE001 — no waiver is the safe answer
        return None


def deliver_now_waiver_for(session: str, msg_id: str):
    """The waiver in force for this session if it covers this row (a chip's press names one message), else None."""
    rec = deliver_now_waiver(session)
    try:
        import deliver_now
        return rec if deliver_now.waives(rec, msg_id) else None
    except Exception:  # noqa: BLE001 — no waiver is the safe answer
        return None


def deliver_now_session_wide(rec) -> bool:
    try:
        import deliver_now
        return deliver_now.session_wide(rec)
    except Exception:  # noqa: BLE001 — unknown = not session-wide, the narrow answer
        return False


def claude_mid_turn_safe(session: str) -> bool:
    """A Claude pane mid-turn may take a typed message (it queues it) only when its composer is on
    screen, empty, and holds no stranded chip, and no hook says it is waiting on a permission.
    A permission dialog replaces the composer, so "no composer visible" refuses it too."""
    hs = hook_state(session)
    if hs is not None and hs[0] == "waiting_permission":
        return False
    _, line, ok = pane_split(session, "claude")
    if not ok:
        return False
    if composer_has_stranded_chip(line):
        return False
    ansi = tmux("capture-pane", "-t", session, "-e", "-p")
    if ansi.returncode != 0:
        return False
    sig = PROMPT_SIGNATURES["claude"]
    prompt_lines = [l for l in ansi.stdout.split("\n") if sig["prompt_char"] in l]
    if not prompt_lines:
        return False
    return input_line_state(prompt_lines[-1], sig) != "typed"


# --- Stuck machine-nudge submission ---------------------------------------------------
# A machine-authored nudge typed into a pane with `tmux send-keys "<text>" Enter` in ONE call
# arrives as a single burst; the claude composer classifies the burst as a paste and inserts the \r as a
# literal newline, so the line sits in the composer unsubmitted. The seat then reads as not-idle
# (typed-text guard) and EVERY message to it is held until someone presses Enter. These shapes
# are never typed by a person, so an unattached pane holding one gets a bare Enter from us.
BOT_NUDGE_PATTERNS = (
    re.compile(r"^\[MSG from", re.I),
    re.compile(r"^check (your )?inbox\b", re.I),
    re.compile(r"^drain your inbox\b", re.I),
    re.compile(r"^you are (promoted|the (newly promoted )?canonical)\b", re.I),
    # A seat's BOOT line (spawn-agent.sh inject_prompt): "You are <id>. Read /tmp/agent-init-<id>.md ..." or the
    # roster resume wake "You are <id>, resumed (session ...) ...". intentmagic-tiers sat 20 min with it unsubmitted (12-05).
    re.compile(r"^you are [\w.-]+\. read /tmp/agent-init-[\w.-]+\.md\b", re.I),
    re.compile(r"^you are [\w.-]+, resumed \(session [\w-]+\) after a crash by roster-resume-all\b", re.I),
    re.compile(r"^read /tmp/agent-(msg|init)-[\w.-]+\.md\b", re.I),
    # The longer wake form, with the assigned work appended after the command: an
    # end-of-line-only rule misses it and leaves our own text blocking the seat.
    re.compile(r"^read your durable inbox with:\s*python3\s+\S*msg_store\.py\s+inbox\s+--agent\s+\S+\b", re.I),
    re.compile(r"python3 ~?/?\S*msg_store\.py inbox --agent \S+\s*$", re.I),
)

# Runtimes whose composer is a single line we can read whole. agy's composer is multi-line and
# pane_split hands back everything under the last '>' line, so a person's text after a nudge
# would be submitted with it: never press Enter there.
_BOT_NUDGE_RUNTIMES = ("claude", "codex")


def is_bot_nudge_text(text: str) -> bool:
    t = (text or "").strip()
    return bool(t) and any(p.search(t) for p in BOT_NUDGE_PATTERNS)


def stuck_bot_nudge(session: str, runtime: str = DEFAULT_RUNTIME) -> str | None:
    """A TYPED (non-dim) composer line that matches a known machine-authored nudge shape.
    Ghost suggestions (dim) and human drafts are never matched; runtimes outside
    _BOT_NUDGE_RUNTIMES (agy, grok, unknown) are never matched."""
    if runtime not in _BOT_NUDGE_RUNTIMES:
        return None
    sig = PROMPT_SIGNATURES.get(runtime, PROMPT_SIGNATURES[DEFAULT_RUNTIME])
    prompt_char = sig["prompt_char"]
    ansi = tmux("capture-pane", "-t", session, "-e", "-p")
    if ansi.returncode != 0:
        return None
    prompt_lines = [l for l in ansi.stdout.split("\n") if prompt_char in l]
    if not prompt_lines or input_line_state(prompt_lines[-1], sig) != "typed":
        return None
    _, input_line, ok = pane_split(session, runtime)
    if not ok:
        return None
    if runtime == "codex":
        input_line = _codex_composer_block(session) or input_line
    content = input_line.split(prompt_char, 1)[-1].strip().lstrip("\u00a0").strip()
    return content if is_bot_nudge_text(content) else None


def submit_stuck_bot_nudge(session: str, runtime: str = DEFAULT_RUNTIME) -> bool:
    """Press ONE bare Enter on a stuck bot nudge (never re-send text), verify it left the
    composer, log by effect. Caller guarantees the pane is unattached."""
    stuck = stuck_bot_nudge(session, runtime)
    if not stuck:
        return False
    tmux("send-keys", "-t", session, "Enter")
    time.sleep(1.5)
    if stuck_bot_nudge(session, runtime):
        log(f"STUCK-NUDGE {session}: Enter did not submit {stuck[:60]!r}; leaving for next cycle")
        return False
    log(f"STUCK-NUDGE {session}: submitted a machine nudge left unsubmitted in the composer: {stuck[:80]!r}")
    return True


# --- Stuck-injection self-cleanup ---------------------------------------------

def _grok_live_composer_is_typed(session: str, sig: dict) -> bool:
    """True only when router delivery into grok is armed AND the live grok composer holds
    typed text. Grok's prompt glyph is also Claude's, and the stuck-injection pass runs before
    the idle gate and sends C-u / Enter, so an unarmed grok pane must match nothing. Any reader
    or capture failure => False (never type)."""
    try:
        import grok_context
        armed = grok_context.delivery_armed()
    except Exception:  # noqa: BLE001 — a reader fault must not type
        return False
    if not armed:
        return False
    ansi = tmux("capture-pane", "-t", session, "-e", "-p")
    if ansi.returncode != 0:
        return False
    return grok_composer_line_state(ansi.stdout, sig) == "typed"


def stuck_own_message(session: str, runtime: str = DEFAULT_RUNTIME) -> str | None:
    """If the input line holds a TYPED (non-dim) line that starts with our own
    '[MSG from' marker, it's a router injection whose Enter was swallowed —
    OURS to clean. Returns the stuck text, else None. Humans never type the
    marker; ghost suggestions are dim (classified 'ghost', not 'typed').

    #1b: runtime-signature-aware — finds the input line by the runtime's
    prompt_char (default claude ⇒ byte-identical)."""
    sig = PROMPT_SIGNATURES.get(runtime, PROMPT_SIGNATURES[DEFAULT_RUNTIME])
    if runtime == "grok" and not _grok_live_composer_is_typed(session, sig):
        return None
    prompt_char = sig["prompt_char"]
    ansi = tmux("capture-pane", "-t", session, "-e", "-p")
    if ansi.returncode != 0:
        return None
    prompt_lines = [l for l in ansi.stdout.split("\n") if prompt_char in l]
    if not prompt_lines:
        return None
    if input_line_state(prompt_lines[-1], sig) != "typed":
        return None
    _, input_line, ok = pane_split(session, runtime)
    if not ok:
        return None
    if runtime == "codex":
        input_line = _codex_composer_block(session) or input_line
    content = input_line.split(prompt_char, 1)[-1].strip().lstrip("\u00a0").strip()
    if content.startswith("[MSG from"):
        if runtime == "gemini" and not _is_exactly_one_injection(content):
            # agy's composer is multi-line and pane_split hands back everything under the last
            # '>' line. Our marker FIRST with a person's text after it (appended, or on a second
            # line) would pass a start-only gate, and C-u then clears the CURSOR's line: theirs.
            # So for agy the composer must hold exactly one router injection: the marker at the
            # start and the template's fixed trailer at the end (orchestraos-builder, #427 review).
            log(f"CLEANUP skipped {session}: the agy composer holds our marker plus other text "
                f"(end anchor); zero keys, a person clears it")
            return None
        return content
    return None


# The shape of a router injection (format_injection): the marker, the subject, " — Read
# /tmp/agent-msg-<id>.md and act on it. To reply: python3 <msg_store> send --from <seat> --to <X>
# --type reply --subject '<...>' --body 'your reply'". Checked as a whole, not by its two ends.
_INJECTION_RE = re.compile(
    r"^\[MSG from \S+ \| \S+\].*? \u2014 Read /tmp/agent-msg-[A-Za-z0-9_]+\.md and act on it\. "
    r"To reply: python3 \S+ send --from \S+ --to \S+ --type reply --subject '[^']{0,80}' --body 'your reply'$")


def _is_exactly_one_injection(content: str) -> bool:
    """True when the WHOLE composer (every line under the prompt down to the box's bottom border,
    blank lines included: a blank line is a person's paragraph break, not the end of the composer;
    whitespace-normalised so an 80-column wrap still matches) is one router injection and nothing
    else: exactly one marker, and the full template shape from the marker to the trailer. Two
    injections, a draft under a blank line, words after the trailer, or words inserted after the
    first sentence all fail. Residual: text a person inserts INSIDE the subject span cannot be
    told from the subject itself (the subject is free text)."""
    norm = _agy_composer_text(content)
    return norm.count("[MSG from") == 1 and _INJECTION_RE.match(norm) is not None


def _agy_composer_text(content: str) -> str:
    """The composer's text: every line under the prompt down to the box border (blank lines kept:
    a person's paragraph break), whitespace-normalised so an 80-column wrap reads as one line."""
    lines = []
    for ln in content.split("\n"):
        if _is_agy_box_border(ln):
            break
        lines.append(ln.strip())
    return " ".join(" ".join(lines).split())


# The router's OWN prefix tokens, which sit between the marker and the subject and can change
# between injection and cleanup: "(sent Nm ago)", the stale banner "[SENT Nm AGO — ...]", and
# upper-case bracket tags such as "[LOOP-SUSPECT depth=3]". Only a LEADING run of these is
# removed, so a person's "[hi]" or "(sent now)" inside the subject stays and fails equality
# (codex peer review, round 4).
_ROUTER_PREFIX_TOKENS_RE = re.compile(
    r"^(?:\s*(?:\(sent \d+m ago\)|\[SENT [^\]]*\]|\[[A-Z][A-Z0-9 _=:.-]*\]))*")
_INJECTION_SPLIT_RE = re.compile(r"^(\[MSG from [^\]]+\])(.*?) \u2014 Read (.*)$")


def _composer_is_exactly_this_injection(content: str, expected: str) -> bool:
    """The agy composer holds exactly the injection the router wrote for THIS message, rebuilt
    from the store (format_injection), and nothing else. Compared in three parts: the marker,
    exactly; the middle = what is left after the router's own LEADING prefix tokens are removed
    from both sides, which on the expected side is the stored subject, exactly; the tail from
    " — Read " to the end, exactly (same install, same msg_store path). A person's edit anywhere
    (the subject, a bracket or "(sent ...)" typed into it, the path, anything appended) fails."""
    got = _INJECTION_SPLIT_RE.match(_agy_composer_text(content))
    exp = _INJECTION_SPLIT_RE.match(" ".join(expected.split()))
    if not got or not exp:
        return False

    def middle(m):
        return " ".join(_ROUTER_PREFIX_TOKENS_RE.sub("", m.group(2)).split())

    def tail(m):
        return m.group(3)
    return got.group(1) == exp.group(1) and middle(got) == middle(exp) and tail(got) == tail(exp)


# agy draws its composer box with full-width, unindented runs of U+2500 (every real capture under
# fixtures/agy: 80 of them at 80 columns). A person's "---" separator is ASCII and short, and any
# line a person types in the composer is indented: content, not chrome (codex peer review of #427).
_AGY_BORDER_MIN = 20


def _is_agy_box_border(raw_line: str) -> bool:
    """agy's box border starts at column 0 and runs the pane width in U+2500. Everything a person
    types inside the composer is indented (two spaces under the '>' line), so an indented run of
    box characters is content (codex peer review of #427)."""
    return (bool(raw_line) and not raw_line[0].isspace() and len(raw_line.rstrip()) >= _AGY_BORDER_MIN
            and set(raw_line.rstrip()) == {"\u2500"})



def _codex_composer_block(session: str) -> str | None:
    """The whole Codex composer as ONE string: the last '\u203a' line plus its 2-space-indented
    continuation lines, up to the blank line above the footer (real capture,
    fixtures/codex/stuck_marker_0.153.4). Continuations are joined with no separator so a path
    Codex wrapped at a hyphen ('/tmp/agent-msg-' + 'msg_x.md') comes back whole; the requeue
    regex needs the full /tmp/agent-msg-<id>.md, which on an 80-column pane lands on line 2."""
    cap = tmux("capture-pane", "-t", session, "-p", "-S", "-50")
    if cap.returncode != 0:
        return None
    lines = cap.stdout.split("\n")
    starts = [i for i, l in enumerate(lines) if l.lstrip().startswith("\u203a")]
    if not starts:
        return None
    block = [lines[starts[-1]]]
    for l in lines[starts[-1] + 1:]:
        if not l.strip() or not l.startswith("  "):
            break
        block.append(l[2:])
    return "".join(block)


def agy_cleanup_disabled() -> bool:
    """ROUTER_AGY_CLEANUP_DISABLED=1 (env) or ~/runtime/ROUTER_AGY_CLEANUP_DISABLED (file) turns the
    agy/Gemini stuck-composer cleanup OFF again. On by default since the marker gate on human text
    was proven on real agy screens (gm, msg_aa56b181); this exists only as an instant undo."""
    if os.environ.get("ROUTER_AGY_CLEANUP_DISABLED") == "1":
        return True
    try:
        return (Path.home() / "runtime" / "ROUTER_AGY_CLEANUP_DISABLED").exists()
    except OSError:
        return False


def cleanup_stuck_injection(session: str, store,
                            runtime: str = DEFAULT_RUNTIME) -> bool:
    """Clear our own stuck [MSG] line (C-u), verify it cleared, and requeue the
    referenced message so it redelivers cleanly. Never touches human text —
    caller guarantees the line starts with our marker. Incident 2026-07-19:
    a stuck router line froze all delivery to an agent until a human (well,
    another agent, badly) intervened.

    #1b: runtime-signature-aware (default claude ⇒ byte-identical)."""
    stuck = stuck_own_message(session, runtime)
    if not stuck:
        return False
    if runtime == "gemini":
        # Exactly THIS message's injection, rebuilt from the store, or zero keys. The shape check
        # in stuck_own_message cannot see an edit inside the subject span; equality can.
        ref = re.search(r"/tmp/agent-msg-([A-Za-z0-9_]+)\.md", stuck)
        msg = None
        try:
            msg = store.get(ref.group(1)) if (store is not None and ref) else None
        except Exception:  # noqa: BLE001 — a store error is "not provably ours": zero keys
            msg = None
        if not msg or not _composer_is_exactly_this_injection(stuck, format_injection(msg, store)):
            log(f"CLEANUP skipped {session}: the agy composer is not exactly the outstanding "
                f"injection (edited, or the message is gone); zero keys, a person clears it")
            return False
    if runtime == "gemini" and agy_cleanup_disabled():
        # The undo switch: zero keys, named reason. (The cleanup only ever clears a line that starts
        # with our own [MSG from marker; proven on real agy typed/stuck screens, fixtures/agy.)
        log(f"CLEANUP skipped {session}: agy stuck-marker cleanup is disabled "
            f"(ROUTER_AGY_CLEANUP_DISABLED); our line stays until a person clears it")
        return False
    tmux("send-keys", "-t", session, "C-u")
    time.sleep(1)
    if stuck_own_message(session, runtime):
        log(f"CLEANUP failed to clear stuck [MSG] line in {session} — leaving for next cycle")
        return False
    # Requeue: the marker line names the msg file — msg id is in the path
    m = re.search(r"/tmp/agent-msg-([A-Za-z0-9_]+)\.md", stuck)
    if m:
        msg_id = m.group(1)
        with store._conn() as conn:
            cur = conn.execute(
                "UPDATE messages SET status='pending', error='router: requeued after stuck-injection cleanup' "
                "WHERE id=? AND status IN ('delivered','processing','failed')",
                (msg_id,),
            )
            if cur.rowcount:
                log(f"CLEANUP {session}: cleared stuck line, requeued {msg_id}")
                return True
    log(f"CLEANUP {session}: cleared stuck [MSG] line (no requeuable id parsed)")
    return True


# --- Delivery -----------------------------------------------------------------

def pane_split(session: str, runtime: str = DEFAULT_RUNTIME):
    """Return (scrollback_lines, input_line, ok). input_line = last prompt line
    for the agent's RUNTIME (❯ for claude, > for gemini/agy); scrollback =
    everything above it.

    #1b (the operator-gated router arm): the delivery path split on a hardcoded ❯, so an
    agy/Gemini pane — whose prompt is '>' and whose PROSE can contain a ❯ — would
    pick the WRONG line and mis-deliver (paste/parse against a prose line, not the
    real input box). Keying the split on the runtime's prompt_char (the SAME
    PROMPT_SIGNATURES the idle-gate uses) picks the real input line. Default
    runtime=claude ⇒ byte-identical to before."""
    prompt_char = PROMPT_SIGNATURES.get(
        runtime, PROMPT_SIGNATURES[DEFAULT_RUNTIME])["prompt_char"]
    cap = tmux("capture-pane", "-t", session, "-p", "-S", "-50")
    if cap.returncode != 0:
        return [], "", False
    lines = cap.stdout.split("\n")
    last_prompt = -1
    for i, l in enumerate(lines):
        if prompt_char in l:
            last_prompt = i
    if last_prompt == -1:
        return lines, "", False
    if runtime == "gemini":
        input_chunk = "\n".join(lines[last_prompt:])
        return lines[:last_prompt], input_chunk, True
    return lines[:last_prompt], lines[last_prompt], True


def exit_copy_mode(session: str) -> None:
    """If the pane is in copy/scroll mode, exit it before pasting.

    Copy-mode makes a pane look idle-stable to agent_is_idle(), then swallows
    the pasted Enter (root cause of the 2026-08-08 swallowed-Enter incident).
    Pattern ported from kai-gm-query.sh:40-42. `q` exits copy-mode; Escape is a
    harmless no-op in normal mode, so this is safe to run unconditionally, but
    we gate on pane_in_mode to avoid disturbing a live composer.
    """
    r = tmux("display-message", "-t", session, "-p", "#{pane_in_mode}")
    if r.returncode == 0 and r.stdout.strip() == "1":
        log(f"{session} in copy-mode — exiting before inject")
        tmux("send-keys", "-t", session, "q")
        time.sleep(0.3)
        r2 = tmux("display-message", "-t", session, "-p", "#{pane_in_mode}")
        if r2.returncode == 0 and r2.stdout.strip() == "1":
            # `q` didn't take (some binding overrides) — try Escape as fallback
            tmux("send-keys", "-t", session, "Escape")
            time.sleep(0.3)


# --- E7 bug (msg_56c5cdb8): bracketed-paste chip awareness -------------------
# The Claude CLI collapses a large/multiline paste into a "[Pasted text #N]"
# (optionally "+NN lines") chip. The old literal-text grep never matched the
# chip -> false paste-fail -> RE-paste -> chip accumulation wedging the
# composer AND (composer-occupied) the boundary lane. These helpers make all
# three verification decisions chip-aware; pure so they are hermetically
# testable.
# Claude: '[Pasted text #N +NN lines]'. Codex (0.148): '[Pasted Content N chars]'
# (display compression, content intact — dossier §3). Both are composer chips.
_PASTE_CHIP_RE = re.compile(r'\[Pasted (?:text|Content)[^\]]*\]')


def count_paste_chips(line: str) -> int:
    return len(_PASTE_CHIP_RE.findall(line or ""))


def composer_has_stranded_chip(input_line: str) -> bool:
    """ANY pre-existing chip in the composer = a stranded prior paste. It is
    unattributable (our wedged retry OR a human draft), so the router must
    NEVER paste another chip onto it and NEVER press Enter on it (composer-
    draft law). Hold; note_hold/SLA escalation surfaces it."""
    return count_paste_chips(input_line) > 0


def paste_receipt_ok(input_line: str, probe: str, chips_before: int) -> bool:
    """Stage-1 receipt: the literal probe is visible OR a NEW chip appeared."""
    return (probe[:30] in input_line) or count_paste_chips(input_line) > chips_before


def submit_ok(scrollback, input_line: str, probe: str) -> bool:
    """Stage-2 submission: the input line is clear of BOTH the literal text and
    any chip, AND the content (literal or chip marker) moved into scrollback."""
    p = probe[:30]
    input_clear = p not in input_line and count_paste_chips(input_line) == 0
    in_scrollback = (any(p in l for l in scrollback)
                     or any(_PASTE_CHIP_RE.search(l) for l in scrollback))
    return input_clear and in_scrollback


def codex_pane_is_busy(pane_text: str) -> bool:
    """Codex-only busy read: '◦ Working (Ns • esc to interrupt)'. Enter into a
    WORKING codex pane QUEUES to the next tool boundary (verified, dossier §3) —
    the scrollback-moved receipt would then false-ack a message the model has
    not consumed. So the router holds instead of injecting. The queued-composer
    footer ('tab to queue message') is an equivalent busy signal."""
    txt = pane_text or ""
    return ("\u25e6 Working" in txt) or ("tab to queue message" in txt)


def composer_is_ghost(session: str, runtime: str = DEFAULT_RUNTIME) -> bool:
    """True iff the input line shows ONLY a dim ghost suggestion (input_line_state == 'ghost').

    The plain pane_split read cannot tell a ghost from typed text. After a delivery, Claude
    suggests the LAST submitted message back as a dim ghost, and automated senders often start
    every message with the same 30 characters (their `[MSG from ... | high]` envelope), so the
    next delivery's probe "matched" the ghost: Stage 0.6 skipped the paste and pressed Enter
    on an empty composer forever, and the message never arrived. A ghost is NOT content: it
    counts as empty here. Fail-safe: any read failure => False (keep the conservative guards)."""
    sig = PROMPT_SIGNATURES.get(runtime, PROMPT_SIGNATURES[DEFAULT_RUNTIME])
    ansi = tmux("capture-pane", "-t", session, "-e", "-p")
    if ansi.returncode != 0:
        return False
    prompt_lines = [l for l in (ansi.stdout or "").split("\n") if sig["prompt_char"] in l]
    return bool(prompt_lines) and input_line_state(prompt_lines[-1], sig) == "ghost"


def _ghost_path(session: str, stage: str, msg_id, outcome: str) -> None:
    """One line each time a ghost check DECIDES a delivery: without it a ghost-path delivery
    reads exactly like a normal ACK in the log. grep GHOST-PATH."""
    log(f"GHOST-PATH {session} stage={stage} msg={msg_id or '?'} -> {outcome}")


def _submitted(session: str, runtime: str, scrollback, input_line: str, probe: str,
               stage: str = "2", msg_id=None) -> bool:
    """submit_ok, plus: a GHOST-only composer after Enter means our TYPED text left it (a failed
    submit leaves typed text, not a dim ghost), so the ghost of the message just sent, which
    shares the probe prefix, must not read as "still in the input line" and force a STUCK and a
    duplicate re-delivery next cycle. Still requires the content in scrollback. Only safe because
    Stage 1 never accepts a ghost as a paste receipt.
    NEVER SPLIT from the Stage 1 ghost guard in _inject_unlocked(): with this rule and WITHOUT
    that guard, an unlanded paste over a matching ghost returns 'submitted' = SILENT LOST MAIL.
    Change both or neither."""
    if submit_ok(scrollback, input_line, probe):
        return True
    p = probe[:30]
    in_scrollback = any(p in l for l in scrollback) or any(_PASTE_CHIP_RE.search(l) for l in scrollback)
    if in_scrollback and composer_is_ghost(session, runtime):
        _ghost_path(session, stage, msg_id, "submitted (ghost of the sent text)")
        return True
    return False


def fence_check(session: str, **kw):
    """Log-only pane fence (scripts/lineage_daemon/wal/fence.py): is `session` the canonical pane
    of its lineage? A mismatch is RECORDED in fencing_violations, never blocked, so a retired
    pane that is still receiving mail becomes a number instead of a surprise. Lazy import and
    fail-soft: the fence can never stop a delivery."""
    try:
        _here = os.path.dirname(os.path.abspath(__file__))     # scripts/
        if _here not in sys.path:
            sys.path.insert(0, _here)
        from lineage_daemon.wal.fence import check_pane
        return check_pane(session, **kw)
    except Exception:  # noqa: BLE001 — observe only
        return None


def codex_idle_release(runtime: str, visibly_idle: bool) -> bool:
    """Codex-only equivalent of Claude's end-of-turn queue release.

    Codex emits no Claude-style Stop-hook queue release, so its mail always waited out the
    full breathe window after every turn. Once its own idle prompt is visibly back, that turn
    boundary is treated like Claude's release: only the quiet/breathe delay is skipped. The
    attached-client guard, the cooldown and the once-only claim still apply."""
    return runtime == "codex" and bool(visibly_idle)


# --- Headless seats (scripts/headless_switch.py) --------------------------------------------------
#: How long a headless delivery waits for the CLI's replay echo before leaving the row delivered
#: (not acknowledged), like confirm_processing's window on the pane path.
HEADLESS_ACK_WAIT_S = float(os.environ.get("ROUTER_HEADLESS_ACK_WAIT_S", "15"))


def headless_seat_for(session: str, runtime: str | None = None):
    """The seat id when `session` is a switched-on headless Claude seat, else None. Any failure
    reads as off (the pane path, as before)."""
    try:
        import headless_switch
        return headless_switch.headless_seat(session, runtime, orch_dir=ORCHESTRA_DIR)
    except Exception as e:  # noqa: BLE001 — default off
        log(f"headless switch unreadable for {session}: {e!r} — pane path")
        return None


def headless_deliver(store, msg, seat, agent, forwarded_from=None, *, deliver_now=False,
                     hs=None, ack_wait_s=None) -> str:
    """Deliver one row to a headless seat's supervisor. Returns:
      'submitted'  handed over (store: delivered; acknowledged once the replay echo is seen)
      'down'       no supervisor answers; nothing claimed
      'not-idle'   a turn is running (Deliver now lets a running turn take it, as mid-turn
                   stdin folds into it); nothing claimed
      'waiting'    a question or permission is held; nothing claimed
      'held'       claimed, then refused or cut off: the row goes back to pending
      'failed'     the supervisor gave the message up (no echo after its allowed writes)
      'raced'      another router claimed the row
    The row id is the message id the supervisor dedupes on: a retry of the same row (a crash
    between the hand-over and the store write, a deferred row) can never be written twice."""
    if hs is None:
        import headless_switch as hs
    try:
        st = hs.status(seat, orch_dir=ORCHESTRA_DIR)
    except hs.SupervisorDown:
        return "down"
    state = st.get("state")
    if state == "waiting":
        return "waiting"
    if state != "idle" and not (deliver_now and state == "working"):
        return "not-idle" if state in ("working", "starting", "restarting", "stopping") else "down"
    if not store.claim(msg["id"]):
        return "raced"
    text = injection_text(msg, store)
    if forwarded_from is not None:
        text = f"[fwd from {forwarded_from}] " + text
        merge_forwarded_meta(store, msg["id"], forwarded_from)
    try:
        out = hs.send(seat, text, msg["id"], orch_dir=ORCHESTRA_DIR)
    except hs.SupervisorDown as e:
        store.defer(msg["id"], error=f"router: headless supervisor stopped answering ({e}); deferred")
        log(f"HEADLESS-HELD {msg['id']} -> {agent}: supervisor stopped answering, row re-queued")
        return "held"
    if not out.get("ok"):
        store.defer(msg["id"], error=f"router: headless supervisor refused ({out.get('reason')}); deferred")
        log(f"HEADLESS-HELD {msg['id']} -> {agent}: supervisor refused ({out.get('reason')}), row re-queued")
        return "held"
    if out.get("state") == "failed":
        store.fail(msg["id"], error="router: headless supervisor gave the message up (no echo)")
        log(f"HEADLESS-FAILED {msg['id']} -> {agent}")
        return "failed"
    store.deliver(msg["id"])
    seen = out.get("state")
    if seen not in hs.DELIVERED_STATES:
        seen = hs.wait_delivered(seat, msg["id"], orch_dir=ORCHESTRA_DIR,
                                 timeout=HEADLESS_ACK_WAIT_S if ack_wait_s is None else ack_wait_s)
    if seen in hs.DELIVERED_STATES:
        store.acknowledge(msg["id"])
        log(f"ACKNOWLEDGED {msg['id']} -> {agent} (headless: echo seen)"
            + (" [duplicate id, written once]" if out.get("duplicate") else ""))
    else:
        log(f"DELIVERED {msg['id']} -> {agent} (headless: {seen or 'no answer'}, no echo yet)")
    return "submitted"


# Delivery model: see docs/DELIVERY.md
def inject(session: str, text: str, runtime: str = DEFAULT_RUNTIME, pre_paste=None,
           msg_id=None) -> str:
    """_inject_unlocked under the ONE cross-process pane lock every typer shares (pane_lock.py):
    the gateway, approval_resume, the nudger and the watchers take the same lock, so two senders
    never glue or split each other's text in one pane. Adds one outcome:
      'held'    — another typer holds the pane past the wait; nothing was typed, next tick."""
    # A headless seat's pane holds its supervisor, not a composer: nothing is ever pasted there.
    # Its mail goes through headless_deliver; any other caller that reaches here is held.
    if headless_seat_for(session):
        log(f"{session}: runs headless — nothing pasted into its pane, held for the supervisor path")
        return "held"
    remaining = ROUTER_RUN_LOCK_BUDGET_S - (time.monotonic() - _RUN_STARTED)
    wait_s = max(0.0, min(ROUTER_PANE_LOCK_WAIT_S, remaining))
    try:
        with pane_lock.pane_lock(session, wait_s=wait_s):
            import inject_journal
            # Typed-not-entered journal: _inject_unlocked writes the row only once every guard has
            # passed, right before it pastes (an earlier row would overwrite a crash's leftover row
            # whose text a guard is about to find still in the composer), and marks it typed when
            # the paste is confirmed. Only a row THIS call wrote is ever cleared here.
            rec = []
            # Deliver now's pre-paste look and the row id ride along only when given, so the plain
            # call is unchanged.
            _kw = {"pre_paste": pre_paste} if pre_paste is not None else {}
            if msg_id is not None:
                _kw["msg_id"] = msg_id
            res = _inject_unlocked(session, text, runtime, journal=rec, **_kw)
            if rec and res in ("submitted", "held"):
                # submitted, or nothing was pasted. 'failed' KEEPS its row: a paste can land unseen
                # (an unmarked row is report-only at the reconcile); 'stuck' keeps it as evidence.
                inject_journal.clear(session)
            if res == "stuck":
                # CLEAR-OWN, NEVER STRAND (gm msg_2291dee3): Enter was swallowed. When the input line
                # holds exactly our text and no client is attached (a person could be typing), clear
                # it with C-u, verify, and hand the row back to pending: the words are delivered on a
                # later tick instead of sitting in the composer.
                import inject_journal
                _, line, ok = pane_split(session, runtime)
                _lc = tmux("list-clients", "-t", f"={session}:")
                viewer = _lc.returncode != 0 or bool((_lc.stdout or "").strip())   # fail closed
                own = (not viewer and ok
                       and inject_journal.is_ours(line.strip().lstrip("❯>›\u203a"), text))   # EXACT
                if own:
                    tmux("send-keys", "-t", session, "C-u")
                    time.sleep(0.5)
                    _, line2, ok2 = pane_split(session, runtime)
                    if ok2 and not line2.strip().lstrip("❯>›\u203a").strip():
                        if rec:
                            inject_journal.clear(session)
                        log(f"{session}: Enter swallowed; cleared our own text, row goes back to pending")
                        return "cleared"
            return res
    except pane_lock.PaneBusy:
        log(f"{session}: another sender holds the pane lock — held for the next tick")
        return "held"


def _input_line_typed(session: str, runtime: str = DEFAULT_RUNTIME) -> bool:
    """True when the bottom input line holds real typed text (composer_state's SGR rule: a dim
    ghost suggestion is not typed). A capture that fails, or a screen with no prompt line at all (a
    menu, a TUI still drawing), reads as typed: hold, never paste into what is not a composer."""
    sig = PROMPT_SIGNATURES.get(runtime, PROMPT_SIGNATURES[DEFAULT_RUNTIME])
    ansi = tmux("capture-pane", "-t", session, "-e", "-p")
    if ansi.returncode != 0:
        return True
    if runtime == "grok":
        # Grok's composer has its own reader (the ❯ glyph is also Claude's, and a ❯ in scrollback
        # is not the composer); same "empty" rule as _grok_is_idle, anything else holds.
        return grok_composer_line_state(ansi.stdout or "", sig) != "empty"
    prompt_lines = [l for l in (ansi.stdout or "").split("\n") if sig["prompt_char"] in l]
    return not prompt_lines or input_line_state(prompt_lines[-1], sig) == "typed"


def _inject_unlocked(session: str, text: str, runtime: str = DEFAULT_RUNTIME, journal=None,
                     pre_paste=None, msg_id=None) -> str:
    """Inject with three-stage verification. Returns:
      'submitted'  — text confirmed in scrollback, input line clear
      'stuck'      — text landed in input line but Enter never took (left as-is)
      'held'       — the pane was busy (a working codex / grok turn) before anything was typed
      'failed'     — text never landed at all

    Visibility alone is NOT submission: a swallowed Enter leaves the message
    sitting in the input box, which still shows up in a naive pane capture.
    We verify the text moved ABOVE the prompt and the input line cleared.

    #1b: the pane splits are runtime-signature-aware so paste-receipt + submit
    verification target the RIGHT input line on an agy/Gemini pane (default
    claude ⇒ byte-identical).
    """
    fence_check(session, seam="router")        # record only; delivery unchanged
    probe = text[:60]

    # Stage 0: exit copy-mode if active (else the paste/Enter gets swallowed)
    exit_copy_mode(session)

    # Stage 0.4 (codex busy-hold): never inject into a WORKING codex pane —
    # Enter queues (not submits) there and the stage-2 receipt would false-ack.
    if runtime == "codex":
        cap0 = tmux("capture-pane", "-t", session, "-p")
        if cap0.returncode == 0 and codex_pane_is_busy(cap0.stdout):
            log(f"codex pane {session} is WORKING — busy-hold, no inject (queue-not-submit semantics)")
            return "held"     # nothing typed: the row goes back to pending ("stuck" marked it delivered)

    # Stage 0.45 (grok busy-hold): re-check the seat's own
    # events.jsonl right before typing — a turn that started since the idle gate means
    # the paste would land mid-turn. Holds; never types.
    if runtime == "grok":
        try:
            import grok_context
            _gst = grok_context.seat_turn_state(session)["state"]
        except Exception:  # noqa: BLE001
            _gst = "unknown"
        if _gst != "idle":
            log(f"grok pane {session} turn state={_gst} — busy-hold, no inject")
            return "held"     # nothing typed: the row goes back to pending ("stuck" marked it delivered)

    # Stage 0.5 (E7 repaste guard): an existing chip means a stranded prior
    # paste — never add another, never Enter on unattributed content.
    _, line0, ok0 = pane_split(session, runtime)
    if ok0 and composer_has_stranded_chip(line0):
        if not composer_is_ghost(session, runtime):
            log(f"stranded paste-chip in {session} composer — E7 guard: no repaste, holding")
            return "stuck"
        _ghost_path(session, "0.5", msg_id, "chip is a ghost, not a stranded paste")

    # Stage 0.55 (Deliver now, mid-turn): the caller's last look, right before any key is sent.
    # 'held' = nothing was typed into the pane; the caller returns the row to pending.
    if pre_paste is not None and not pre_paste():
        log(f"DELIVER-NOW pre-paste check failed in {session} -- nothing typed, holding")
        return "held"

    # Stage 0.6 (De-duplication guard): if the probe text is ALREADY in the input
    # line/composer from a previous unsubmitted attempt, never paste another duplicate copy!
    # A dim ghost suggestion that happens to start like our text is not an earlier attempt.
    dup = ok0 and probe[:30] in line0
    if dup and composer_is_ghost(session, runtime):
        _ghost_path(session, "0.6", msg_id, "ghost is not our text, pasting")
        dup = False
    if dup:
        # ...only when the line is EXACTLY our earlier, recorded attempt (a typed row for this very
        # text). Our words with a person's appended, another message's half-sent text, or a draft
        # no typer recorded would all go out under our name. Held; nothing pressed.
        import inject_journal
        if not inject_journal.owns_line(session, line0.strip().lstrip("❯>›\u203a"), text):
            log(f"{session}: the input line starts like our message but is not exactly our recorded attempt — held")
            return "held"
        # The text is ours: this call takes the row over (written and marked typed, as the text is
        # already on the line), so a submit clears it and 'stuck' keeps it. No row, no Enter.
        if journal is not None:
            try:
                inject_journal.record(session, text, text[:40])
                inject_journal.mark_typed(session)
                journal.append(True)
            except OSError as e:
                log(f"{session}: inject journal write failed ({e}); held, nothing pressed")
                return "held"
        log(f"probe already present in {session} input line — skipping repaste, retrying submit")
        for attempt in (1, 2, 3):
            tmux("send-keys", "-t", session, "Enter")
            time.sleep(2)
            scrollback, input_line, ok = pane_split(session, runtime)
            if not ok:
                time.sleep(1)
                continue
            if _submitted(session, runtime, scrollback, input_line, probe, "0.6", msg_id):
                return "submitted"
            time.sleep(1)
        return "stuck"

    # Someone's real typed text (not a dim ghost) on the input line: never paste onto it. It may be
    # a person's draft, or the text of an earlier half-sent message whose journal row this paste
    # would replace. Held; nothing typed.
    if _input_line_typed(session, runtime):
        log(f"{session}: the input line holds typed text — held, nothing pasted")
        return "held"

    # Every guard has passed: the journal row is written now, before the first keystroke. No row,
    # no paste ('held'). `journal` (a list) tells the caller that this call wrote it.
    if journal is not None:
        try:
            import inject_journal
            inject_journal.record(session, text, text[:40])
            journal.append(True)
        except OSError as e:
            log(f"{session}: inject journal write failed ({e}); held, nothing pasted")
            return "held"

    # Stage 1: receipt — paste and confirm it landed (literal text OR new chip)
    landed = False
    chips_first = None
    for attempt in (1, 2):
        _, line_before, okb = pane_split(session, runtime)
        if (attempt == 2 and okb and paste_receipt_ok(line_before, probe, chips_first)
                and not composer_is_ghost(session, runtime)):
            # A slow host: attempt 1 reached the composer after its receipt read. Pasting again
            # delivered one turn carrying the message TWICE (msg_a658d998 -> macos-dev, 12-01).
            log(f"paste attempt 1 landed late in {session} — not pasting again")
            landed = True
            try:
                import inject_journal
                inject_journal.mark_typed(session)
            except OSError:
                pass
            break
        chips_before = count_paste_chips(line_before if okb else "")
        if chips_first is None:
            chips_first = chips_before
        tmux("set-buffer", "-b", "msg-router", text)
        tmux("paste-buffer", "-b", "msg-router", "-t", session, "-d")
        time.sleep(0.7)
        _, input_line, ok = pane_split(session, runtime)
        # A matching DIM ghost is not a receipt: "landed" over a ghost-only composer means the
        # paste never arrived, and accepting it would ACK mail that was never delivered.
        # NEVER SPLIT from _submitted()'s ghost rule (Stage 2): removing THIS guard while that
        # rule stays makes an unlanded paste return 'submitted' = SILENT LOST MAIL.
        # Change both or neither.
        if ok and paste_receipt_ok(input_line, probe, chips_before):
            if not composer_is_ghost(session, runtime):
                landed = True
                try:
                    import inject_journal
                    inject_journal.mark_typed(session)   # our text is in the composer now
                except OSError:
                    pass
                break
            _ghost_path(session, "1", msg_id, "receipt refused (composer is a ghost)")
        log(f"paste attempt {attempt} not in input line of {session}")
        time.sleep(1)
    if not landed:
        return "failed"

    # Stage 2: submission — Enter until the content moves to scrollback
    for attempt in (1, 2, 3):
        tmux("send-keys", "-t", session, "Enter")
        time.sleep(2)
        scrollback, input_line, ok = pane_split(session, runtime)
        if not ok:
            time.sleep(1)
            continue
        if _submitted(session, runtime, scrollback, input_line, probe, "2", msg_id):
            return "submitted"
        if probe[:30] in input_line or count_paste_chips(input_line) > 0:
            log(f"Enter swallowed in {session} (attempt {attempt}) — retrying Enter")
            time.sleep(1)
    # Text is stuck in the input box. Do NOT clear it (could race a human);
    # leave for next cycle's typed-text guard to see and hold off.
    return "stuck"


def capture_text(session: str) -> str:
    cap = tmux("capture-pane", "-t", session, "-p")
    return cap.stdout if cap.returncode == 0 else ""


def confirm_processing(session: str, timeout: int = 20, base_text: str | None = None) -> bool:
    """Stage 3: agent visibly started working (generation markers or pane
    movement) within timeout seconds. base_text = the pane right after the submit, taken by the caller when the
    poll may start later (the confirm pool); else it is taken here."""
    if base_text is None:
        base_text = capture_text(session)
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(3)
        cap = tmux("capture-pane", "-t", session, "-p")
        if cap.returncode != 0:
            continue
        if ("esc to interrupt" in cap.stdout
                or "Running\u2026" in cap.stdout
                or "ctrl+b to run in background" in cap.stdout):
            return True
        if cap.stdout != base_text:
            return True  # pane moved — agent is responding
    return False


CONFIRM_WORKERS = 4
_CONFIRM_POOL = None


def _confirm_pool():
    global _CONFIRM_POOL
    if _CONFIRM_POOL is None:
        from concurrent.futures import ThreadPoolExecutor
        _CONFIRM_POOL = ThreadPoolExecutor(max_workers=CONFIRM_WORKERS, thread_name_prefix="confirm")
    return _CONFIRM_POOL


# The memory ceiling's LIVE gate reads this literal in the running router's source: it parks nothing
# until the router wakes parked seats (scripts/parked_resume.py; the wake block in main()).
MEMORY_CEILING_RESUME_V1 = True


def _confirm_delivery(store, session: str, msg_id: str, agent: str, base_text: str | None = None) -> None:
    """Stage 3 for one delivered row, off the delivery loop: acknowledge it when the seat visibly starts."""
    if confirm_processing(session, base_text=base_text):
        store.acknowledge(msg_id)
        log(f"ACKNOWLEDGED {msg_id} -> {agent} (submitted + processing)")
    else:
        log(f"DELIVERED {msg_id} -> {agent} (submitted, no processing signal in 20s)")


STALE_BANNER_MINUTES = 5   # §9.6 addendum: inject-time banner past this age


def _stale_banner(minutes, superseded, n_min=STALE_BANNER_MINUTES):
    """§9.6 stale-delivery banner (the operator-agreed, mechanical, ZERO judgment — NOT a
    relevance analyzer). Returns the banner string when the row is LATE (age >
    n_min) OR SUPERSEDED (a later same-pair row exists), else None. The token
    states a fact ('sent Xm ago'); the banner COMMANDS a verify — gm saw '7m ago'
    tonight and still re-litigated a settled revert on a late report."""
    if minutes > n_min or superseded:
        return (f"[SENT {minutes}m AGO — world may have moved since; "
                f"verify current state before acting on this]")
    return None


# --- Stale-delivery digest gate (DEC-1787031444, gm commission msg_0aeb0aa8) --
# For protected+attached sessions (canonically gm): when a delivery gap opens,
# 2+ STALE rows batch into ONE index-style digest inject (oldest-first, /tmp
# pointers) instead of interrupting live work as stale singles. The §9.6 banner
# was the warning label on each single; this is the fix. Mechanical throughout
# (banner doctrine: label/batch, never judge). Critical rows are NEVER digested
# (they bypass the attach-hold today; unchanged). gm build binds (msg_39f80ee7):
# (1) hook/gate double-present check via metadata surfaced_by/digested_at
# stamps; (2) shadow-first (--would-digest logs composition, delivers nothing).

PROTECTED_SESSIONS_FILE = str(ORCHESTRA_DIR / "state" / "protected-sessions.json")
DIGEST_DEFAULTS = {"enabled": False, "age_min": 15, "max_rows": 12}
DIGEST_SHADOW = False  # set True by --would-digest at __main__ (bind 2)


def _digest_now():
    return datetime.now(timezone.utc).isoformat()


def digest_config() -> dict:
    """The gm-owned digest knob inside protected-sessions.json. Missing key or
    unreadable file => disabled (fail-closed to today's behavior)."""
    try:
        with open(PROTECTED_SESSIONS_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return dict(DIGEST_DEFAULTS)
    cfg = dict(DIGEST_DEFAULTS)
    d = data.get("digest")
    if isinstance(d, dict):
        cfg.update({k: d[k] for k in DIGEST_DEFAULTS if k in d})
    return cfg


def is_digest_session(session: str) -> bool:
    """Digest scope (spec D2): sessions in the protected[] registry. The
    attach-hold interaction is inherent — mail to an unattended session drains
    normally; the digest only matters when a hold built a stale backlog."""
    try:
        with open(PROTECTED_SESSIONS_FILE) as f:
            return session in (json.load(f).get("protected") or [])
    except (OSError, ValueError):
        return False


def _row_age_minutes(row) -> float:
    try:
        created = datetime.fromisoformat(str(row.get("created_at")))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - created).total_seconds() / 60.0
    except (ValueError, TypeError):
        return 0.0  # unparseable age reads fresh (fail-open to normal delivery)


def _hook_surfaced(row) -> bool:
    """gm bind 1: a row gm's Stop-hook digest already presented (metadata
    surfaced_by) must not be re-presented by this gate."""
    meta = row.get("metadata")
    try:
        m = json.loads(meta) if isinstance(meta, str) else (meta or {})
        return bool(isinstance(m, dict) and m.get("surfaced_by"))
    except (ValueError, TypeError):
        return False


# Double delivery: a pending row the Stop-hook digest already SHOWED the agent (the hook stamps
# metadata surfaced_by + hook_surfaced_at) could ALSO be typed into the pane by this loop before
# the agent acked it, so the agent saw it twice. _hook_surfaced gated only the router's own digest
# path. A shown, still-pending row now waits HOOK_SURFACED_GRACE_S from its LAST surfacing; past
# that it is injected once as before, so an agent that ignored the digest still gets it. A hook
# digest is a NOTICE, not proof an agent consumed the row, so the grace is short: a long grace
# combined with the hook restamping on every Stop would turn into a permanent inbox sink.
# Unreadable stamps deliver as before (never lose mail). Critical rows are never deferred.
HOOK_SURFACED_GRACE_S = int(os.environ.get("ROUTER_HOOK_SURFACED_GRACE_S", "30"))


def _hook_surfaced_at(row):
    """The row's hook_surfaced_at as an aware datetime, or None when absent or unreadable."""
    meta = row.get("metadata")
    try:
        m = json.loads(meta) if isinstance(meta, str) else (meta or {})
        if not isinstance(m, dict) or not m.get("hook_surfaced_at"):
            return None, m if isinstance(m, dict) else {}
        at = datetime.fromisoformat(str(m["hook_surfaced_at"]).replace("Z", "+00:00"))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return at, m
    except (ValueError, TypeError, AttributeError):
        return None, {}


def hook_surfaced_defer(row, now: float):
    """(surfaced_by, seconds_left) when a Stop hook showed this pending row less than
    HOOK_SURFACED_GRACE_S ago and it is not critical; else None (inject as before)."""
    if row.get("priority") == "critical":
        return None
    at, m = _hook_surfaced_at(row)
    if at is None or not m.get("surfaced_by"):
        return None
    age = max(0.0, now - at.timestamp())
    if age >= HOOK_SURFACED_GRACE_S:
        return None
    return str(m["surfaced_by"]), int(HOOK_SURFACED_GRACE_S - age)


def hook_surfaced_ready(row, now: float) -> bool:
    """Whether a hook-only notice exhausted its short duplicate grace.

    An expired notice bypasses the breathe window; otherwise the fresh hook/pane activity
    that came with the notice would turn a short grace into an indefinite delivery hold."""
    if row.get("priority") == "critical":
        return False
    at, _m = _hook_surfaced_at(row)
    if at is None:
        return False
    return now - at.timestamp() >= HOOK_SURFACED_GRACE_S


def partition_for_digest(rows, age_min):
    """(fresh, stale) — stale = age > age_min, never critical, never
    hook-surfaced (those are excluded entirely: already presented). Both lists
    created_at asc."""
    ordered = sorted(rows, key=lambda r: str(r.get("created_at")))
    fresh, stale = [], []
    for r in ordered:
        if _hook_surfaced(r):
            continue
        if r.get("priority") == "critical" or _row_age_minutes(r) <= age_min:
            fresh.append(r)
        else:
            stale.append(r)
    return fresh, stale


def _superseded_candidate(row, store) -> bool:
    """Mechanical only (spec D4): a later same-pair row exists OR the recipient
    demonstrably acted past the thread (replied later in the conversation)."""
    if store.has_superseding_row(row.get("from_agent"), row.get("to_agent"),
                                 row.get("created_at")):
        return True
    replied = getattr(store, "recipient_replied_after", None)
    if callable(replied):
        return replied(row.get("conversation_id"), row.get("to_agent"),
                       row.get("created_at"))
    return False


def compose_digest(stale_rows, store) -> str:
    """The index-style digest inject (spec D3): oldest-first subjects with /tmp
    body pointers — the inject stays small (E7 paste-chip lesson); bodies ride
    the existing per-row file mechanism."""
    oldest = int(max(_row_age_minutes(r) for r in stale_rows))
    lines = [f"[DIGEST {len(stale_rows)} stale msgs, oldest {oldest}m — "
             f"batched at your boundary; singles held during attach]"]
    for i, r in enumerate(stale_rows, 1):
        tag = "[SUPERSEDED-CANDIDATE] " if _superseded_candidate(r, store) else ""
        lines.append(
            f"{i}. [from {r.get('from_agent')} | {r.get('priority')} | "
            f"{int(_row_age_minutes(r))}m] {tag}{(r.get('subject') or '')[:70]} "
            f"→ read /tmp/agent-msg-{r['id']}.md")
    lines.append("Reply per-item as usual; SUPERSEDED-CANDIDATE = a newer "
                 "same-thread row exists or you demonstrably acted past this "
                 "thread — verify before acting.")
    return "\n".join(lines)


def deliver_stale_digest(session, store, rows, cfg, *, inject_fn,
                         shadow=False, runtime: str = DEFAULT_RUNTIME) -> int:
    """The gate (spec D1). Returns the number of rows delivered via digest (0 =
    caller proceeds with normal single delivery for everything). Claim ALL
    stale rows pre-compose (CAS; claim-losers drop — boundary condition-A
    shape); inject once; deliver+stamp each on submit, fail ALL on inject-fail
    (backstop retry). Shadow: log composition, write NOTHING."""
    if not cfg.get("enabled"):
        return 0
    _, stale = partition_for_digest(rows, cfg.get("age_min", 15))
    if len(stale) < 2:
        return 0  # a lone stale row keeps today's banner path — 1-row digest is noise
    stale = stale[:cfg.get("max_rows", 12)]  # overflow rolls to the next cycle
    if shadow:
        log(f"[digest-shadow] {session}: WOULD digest {len(stale)} rows: "
            f"{[r['id'] for r in stale]}")
        return 0
    claimed = [r for r in stale if store.claim(r["id"])]
    if len(claimed) < 2:
        # lost the race down to 0/1 — release and let singles handle it
        for r in claimed:
            store.fail(r["id"], error="digest: batch collapsed under claim race")
        return 0
    text = compose_digest(claimed, store)
    res = inject_fn(session, text, runtime)
    if res in ("held", "cleared"):
        # Nothing was delivered and nothing of ours is left in the composer (another sender held
        # the pane, or our swallowed text was cleared). Re-open the rows with their retry budget
        # intact (fail() would spend it); the singles path or the next tick takes them.
        for r in claimed:
            store.defer(r["id"], error=f"digest: {res}; deferred")
        return 0
    if res == "submitted":
        now_iso = _digest_now()
        for r in claimed:
            store.deliver(r["id"])
            stamp = getattr(store, "stamp_metadata", None)
            if callable(stamp):
                stamp(r["id"], digested_at=now_iso)
        log(f"[digest] {session}: delivered {len(claimed)} stale rows in one "
            f"inject: {[r['id'] for r in claimed]}")
        return len(claimed)
    for r in claimed:
        store.fail(r["id"], error="digest inject failed — released to singles/backstop")
    return 0


ENVELOPE_LINT_TYPES = ("task_request", "directive", "request")


def envelope_lint(msg) -> str | None:
    """§9.6-B.4 sender-envelope lint (DEC-1787032722, FLAG-ONLY v1).

    Drive-class rows should carry machine-readable `reason` + `contributes_to`
    in metadata (justification as a field, not a hope). Returns a
    comma-separated list of the MISSING keys, or None when: not drive-class,
    envelope complete, or already linted (idempotent — `envelope_linted_at`
    stamp short-circuits so ticks don't re-stamp).

    LOAD-BEARING RESTRAINT (gm APPROVE bind): this NEVER affects delivery —
    no deprioritization, no reorder, no hold. Deprioritization is a separate
    future decision gated on flag-soak evidence."""
    if msg.get("type") not in ENVELOPE_LINT_TYPES:
        return None
    md = msg.get("metadata")
    if isinstance(md, str):
        try:
            md = json.loads(md)
        except (ValueError, TypeError):
            md = {}
    if not isinstance(md, dict):
        md = {}
    if md.get("envelope_linted_at"):
        return None
    missing = [k for k in ("reason", "contributes_to") if not md.get(k)]
    return ",".join(missing) if missing else None


def format_injection(msg, store) -> str:
    """Short prefix-marked line; full body goes to a file the agent reads.

    The [MSG ...] prefix visually distinguishes router-injected text from
    anything a human typed (humans don't type the marker), and from ghost
    suggestions (which are never submitted).

    Prefix tokens (in order after [MSG from X | prio]):
      [FINAL]              — metadata.closes_thread is truthy
      [LOOP-SUSPECT depth=N] — depth >= 3 (informational only; delivery never held)
      (sent Xm ago)        — always present; minutes since created_at (UTC)
    """
    import re as _re

    # --- 1. Compute depth = max(parent_chain_len, re_prefix_count) -----------
    # parent_chain_len: walk parent_id up the chain, cap at 10, guard cycles
    parent_chain_len = 0
    seen_ids = set()
    current = msg
    while True:
        pid = current.get("parent_id")
        if not pid or pid in seen_ids or parent_chain_len >= 10:
            break
        seen_ids.add(pid)
        try:
            parent = store.get(pid)
        except Exception:
            break  # transient store error — treat as chain end
        if parent is None:
            break
        parent_chain_len += 1
        current = parent

    # re_prefix_count: count leading "re:" tokens in subject (case-insensitive)
    subject = msg.get("subject") or ""
    re_match = _re.match(r'^(\s*[Rr][Ee]:\s*)+', subject)
    if re_match:
        re_prefix_count = len(_re.findall(r'[Rr][Ee]:', re_match.group(0)))
    else:
        re_prefix_count = 0

    depth = max(parent_chain_len, re_prefix_count)

    # --- 2. Parse metadata for closes_thread ---------------------------------
    closes_thread = False
    try:
        raw_meta = msg.get("metadata")
        if raw_meta:
            meta = json.loads(raw_meta)
            closes_thread = bool(meta.get("closes_thread"))
    except Exception:
        pass  # bad JSON → treat as no closes_thread

    # --- 3. Compute staleness (minutes since created_at, UTC) ----------------
    staleness_token = "(sent ?m ago)"
    try:
        raw_ts = msg.get("created_at") or ""
        # Handle both ISO-8601 with T+tz and sqlite space-separated UTC
        raw_ts = raw_ts.strip()
        if raw_ts:
            # Normalise: replace space separator with T if no T present
            if "T" not in raw_ts:
                raw_ts = raw_ts.replace(" ", "T", 1)
            # Parse; if no tz info assume UTC
            try:
                dt = datetime.fromisoformat(raw_ts)
            except ValueError:
                dt = None
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                now_utc = datetime.now(tz=timezone.utc)
                minutes = max(0, int((now_utc - dt).total_seconds() // 60))
                staleness_token = f"(sent {minutes}m ago)"
    except Exception:
        pass  # malformed timestamp → omit staleness token

    # --- 3b. §9.6 stale-delivery banner: late OR superseded -> command a verify.
    # UPGRADES the plain '(sent Xm ago)' token (fact) to a banner (verify command).
    # deliver_raw rows never reach here (injection_text short-circuits to raw body),
    # so the operator's chat stays unwrapped — banner is [MSG]-envelope agent traffic only.
    minutes_late = None
    try:
        # reuse the minutes computed in step 3 (parsed from created_at)
        if staleness_token and staleness_token.startswith("(sent "):
            minutes_late = int(staleness_token.split()[1].rstrip("m"))
    except (ValueError, IndexError):
        minutes_late = None
    superseded = False
    try:
        has_sup = getattr(store, "has_superseding_row", None)
        if callable(has_sup):
            superseded = bool(has_sup(msg.get("from_agent"), msg.get("to_agent"),
                                      msg.get("created_at") or ""))
    except Exception:  # noqa: BLE001 — a superseding-check error never blocks delivery
        superseded = False
    banner = _stale_banner(minutes_late, superseded) if minutes_late is not None \
        else (_stale_banner(0, True) if superseded else None)

    # --- 4. Build prefix tokens list -----------------------------------------
    prefix_tokens = []
    if closes_thread:
        prefix_tokens.append("[FINAL]")
    if depth >= 3:
        prefix_tokens.append(f"[LOOP-SUSPECT depth={depth}]")
    if banner:
        prefix_tokens.append(banner)          # banner REPLACES the plain token
    elif staleness_token:
        prefix_tokens.append(staleness_token)

    prefix_str = (" " + " ".join(prefix_tokens)) if prefix_tokens else ""

    # --- 5. Write body file --------------------------------------------------
    msg_file = Path(f"/tmp/agent-msg-{msg['id']}.md")
    body = (
        f"# Message {msg['id']}\n"
        f"From: {msg['from_agent']}\nType: {msg['type']}\nPriority: {msg['priority']}\n"
        f"Sent: {msg['created_at']}\nSubject: {msg.get('subject') or '(none)'}\n"
        f"If this message is marked [FINAL]: do NOT reply unless it explicitly asks a question.\n\n"
        f"{msg.get('body') or ''}\n"
    )
    msg_file.write_text(body)

    # --- 6. Return short injection line --------------------------------------
    return (
        f"[MSG from {msg['from_agent']} | {msg['priority']}]{prefix_str} "
        f"{(msg.get('subject') or 'message')[:80]} — Read {msg_file} and act on it. "
        f"To reply: python3 {MSG_STORE_CLI} send "
        f"--from YOUR_AGENT_ID --to {msg['from_agent']} --type reply "
        f"--subject 're: {(msg.get('subject') or '')[:40]}' --body 'your reply'"
    )


def _breathe_exempt(msg) -> bool:
    """True if a row skips ONLY the 600s breathe window (recent-activity quiet-
    wait). Exempt: critical (always was), high (the operator latency push 2026-08-16 — a
    high-pri arm-package sat 8+min in breathe), and §9.6 held rows (queued FOR the
    turn boundary). This trims quiet-wait latency for urgent mail WITHOUT touching
    the other guards: the attach-hold (human mid-convo), agent_is_idle (typed-text
    clobber / idle-oracle), cooldown, and once-only delivery all still apply."""
    return msg.get("priority") in ("critical", "high") or _is_held_row(msg)


def _is_held_row(msg) -> bool:
    """True for a §9.6 gateway-HELD row (metadata.held_for_boundary) — a message
    the operator explicitly queued to a mid-turn agent for delivery AT its turn boundary.
    Such a row is EXEMPT from the 600s 'breathe' window: the breathe gate delays
    for recent-conversation cadence, but a held row's whole purpose is to land the
    moment the held-past turn ends (the agent just went idle = the boundary we
    waited for). It still respects agent_is_idle (typed-text clobber guard), the
    attach guard, cooldown, and once-only verified delivery. Fail-safe: any
    metadata parse error -> not held (keeps the conservative breathe gate)."""
    meta = msg.get("metadata")
    if not meta:
        return False
    try:
        m = json.loads(meta) if isinstance(meta, str) else meta
        return bool(isinstance(m, dict) and m.get("held_for_boundary"))
    except (ValueError, TypeError):
        return False


def injection_text(msg, store) -> str:
    """§9.6 P0 boundary delivery: a gateway-HELD direct message
    (metadata.deliver_raw — written by watch_gateway._hold_for_boundary when a
    mid-turn send was accepted-and-held) is delivered as the RAW body. It IS a
    user turn deferred to the target's turn boundary, NOT an inter-agent [MSG]
    envelope — so it must land exactly as the sender typed it, no marker, no
    'read this file' wrapper. Every other message keeps the marked envelope.
    Fail-safe: any metadata parse error falls back to the envelope."""
    meta = msg.get("metadata")
    if meta:
        try:
            m = json.loads(meta) if isinstance(meta, str) else meta
            if isinstance(m, dict) and m.get("deliver_raw"):
                return msg.get("body") or ""
        except (ValueError, TypeError):
            pass
    return format_injection(msg, store)


# --- Cooldowns ----------------------------------------------------------------

def load_cooldowns() -> dict:
    try:
        return json.loads(COOLDOWN_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_cooldowns(cd: dict):
    """Merge into the file, newest stamp per seat wins, under a lock, by atomic replace. The router saves the dict it
    loaded at pass start, and send-time delivery (scripts/send_time_delivery.py) stamps seats during the pass: a
    plain overwrite dropped those stamps, and a read mid-write saw partial JSON and wiped every seat's cooldown."""
    import fcntl
    import tempfile
    lock = COOLDOWN_FILE.with_name(COOLDOWN_FILE.name + ".lock")
    with open(lock, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        merged = load_cooldowns()
        for seat, ts in (cd or {}).items():
            if ts > merged.get(seat, 0):
                merged[seat] = ts
        fd, tmp = tempfile.mkstemp(prefix=".cooldowns.", dir=str(COOLDOWN_FILE.parent))
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(merged, fh)
            os.replace(tmp, COOLDOWN_FILE)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def load_downs() -> dict:
    """DOWN-seat anchors + page throttle. Persisted so an outage's age and its page throttle
    survive a router restart; a fresh anchor each cycle would page forever claiming '0m down'.
    Unreadable/absent => {} (an outage simply re-anchors)."""
    try:
        d = json.loads(DOWN_FILE.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_downs(d: dict):
    """Persist DOWN state. Fail-soft: losing this file costs a re-anchor, never mail."""
    try:
        DOWN_FILE.parent.mkdir(parents=True, exist_ok=True)
        DOWN_FILE.write_text(json.dumps(d, indent=1))
    except OSError as e:
        log(f"[down-state] persist failed (non-fatal): {e}")


def _detector_status(session: str) -> dict:
    """The state detector's answer for a session, or {} when it cannot be consulted.
    Separate seam so tests inject it and the DOWN probe never re-implements liveness."""
    import importlib
    A = importlib.import_module("agent-status")
    return A.get_agent_status(session) or {}


def seat_is_down(session: str, cache: dict | None = None,
                 errors: list | None = None) -> bool:
    """True when the seat's agent process IS GONE while its tmux pane survives (a clean exit
    leaves a shell prompt; every pane-existence check reads healthy and agent_is_idle says
    'not-idle' forever).

    The detector is the witness, never the pane: state=='stopped', or an explicit
    process.running False.

    FAIL-SAFE IN THE OTHER DIRECTION than agent_is_idle: an unreadable detector returns False
    (not down). agent_is_idle fails toward HOLD because a wrong delivery clobbers a live pane;
    this fails toward NOT-PAGING because a wrong page wakes people at night and a paging storm
    on a detector outage trains everyone to ignore pages. A probe error is appended to `errors`
    so a BLIND detector is itself paged once (note_detector_health).

    `cache` is a per-cycle dict: a stopped seat with N queued rows costs ONE probe, not N."""
    if cache is not None and session in cache:
        return cache[session]
    down = False
    try:
        st = _detector_status(session)
        proc = st.get("process") or {}
        down = st.get("state") == "stopped" or proc.get("running") is False
    except Exception as e:  # noqa: BLE001 — never let a detector fault page or crash the router
        down = False
        if errors is not None:
            errors.append((session, repr(e)))
    if cache is not None:
        cache[session] = down
    return down


def mark_seat_down(down_state: dict, seat: str, now: float) -> float:
    """Anchor the outage at the FIRST cycle the router saw it, persisted. Never inferred from a
    process start: a resumed seat must not inherit a stale age. Returns the anchor."""
    rec = down_state.setdefault(seat, {})
    if not rec.get("first_seen"):
        rec["first_seen"] = now
    return rec["first_seen"]


def _fmt_down(seconds: float) -> str:
    s = int(max(0, seconds))
    h, m = s // 3600, (s % 3600) // 60
    return f"{h}h{m:02d}m" if h else f"{m}m"


# --- Test seats (orchestra spawn / agent create --test) ---------------------------------------------
#: Seats whose registry row says test: true, set once per cycle from the registry (set_test_seats).
#: A test seat's mail is delivered as any seat's; only the alarms ABOUT it (down pages, the
#: recovered page, hold escalations) are skipped: it is a throwaway its integrator watches.
TEST_SEATS: set = set()


def set_test_seats(reg_agents) -> set:
    global TEST_SEATS
    try:
        TEST_SEATS = {name for name, row in (reg_agents or {}).items()
                      if isinstance(row, dict) and row.get("test") is True}
        TEST_SEATS |= {row.get("tmux_session") for name, row in (reg_agents or {}).items()
                       if name in TEST_SEATS and row.get("tmux_session")}
    except Exception:  # noqa: BLE001 — no test seats known: every seat is paged as before
        TEST_SEATS = set()
    return TEST_SEATS


def load_test_seats() -> set:
    """set_test_seats from registry.json, read the way the router's other registry reads are. An
    unreadable file means no test seats this cycle (every seat is paged as before)."""
    try:
        rows = json.loads(REGISTRY.read_text()).get("agents", {})
    except (json.JSONDecodeError, OSError, AttributeError):
        rows = {}
    return set_test_seats(rows)


def is_test_seat(seat) -> bool:
    return bool(seat) and seat in TEST_SEATS


def clear_seat_down(down_state: dict, seat: str, now: float | None = None,
                    send_clear: bool = True) -> None:
    """The seat answered again: drop the anchor so its held rows retry normally and a LATER
    outage gets a fresh age. If the owner was told this outage STARTED, tell them ONCE that it
    ENDED: an alarm that never says it is over is the mirror failure of a silent one."""
    rec = down_state.pop(seat, None)
    if not send_clear or not rec or not rec.get("owner_paged_at") or is_test_seat(seat):
        return
    now = time.time() if now is None else now
    down_for = _fmt_down(now - rec.get("first_seen", now))
    try:
        _send_page(OWNER_CHANNEL,
                   f"[RECOVERED] {seat}: answering again after {down_for}",
                   f"{seat} is back: the detector reads it live again, so the messages held "
                   f"for it are retried now. It was down {down_for}. You are told because you "
                   f"were told it went down.")
    except Exception as e:  # noqa: BLE001 — a failed clear-page must never break the cycle
        log(f"[down-page] clear-page for {seat} failed: {e}")


def _identity_note(seat: str, agent: str | None) -> str:
    """The probe measures the SESSION (what has a pane); the count is the AGENT's mail. They
    diverge only on a forwarded row, and a reader must not be surprised by that."""
    if not agent or agent == seat:
        return ""
    return (f"NOTE: the pane is the session '{seat}'; the queued mail is addressed to the agent "
            f"'{agent}'. The probe measures the pane, the count is the agent's mail.\n")


def _session_generation_retired(session: str, db_path=None) -> bool:
    """True when `session` is a '<root>-gN' / '-genN' generation session whose generations row is retired: a blue
    the swap retired and renamed, whose agent exits on purpose. Its outage is the swap, never a page (gm msg_71f8f4d6,
    12-03: every swap paged gm and the owner [DOWN] for the old generation). Fails OPEN to False (page as before) on
    any read error or a name that is no generation's."""
    m = re.match(r"^(.+)-g(?:en)?(\d+)$", session or "")
    if not m:
        return False
    try:
        c = sqlite3.connect(f"file:{db_path or _registry_db_path()}?mode=ro", uri=True, timeout=3)
        try:
            row = c.execute("SELECT retired_at FROM generations WHERE root=? AND generation=? "
                            "ORDER BY id DESC LIMIT 1", [m.group(1), int(m.group(2))]).fetchone()
        finally:
            c.close()
        return bool(row and row[0])
    except Exception:  # noqa: BLE001 - unreadable DB = no signal: page as before
        return False


#: A boot alias is not paged DOWN this long after its generation was promoted: the swap renames its pane to the root
#: moments after the promotion, so a probe in between reads the alias as gone (gm msg_1121ecc1, 12-03).
PROMOTED_ALIAS_GRACE_S = 300


def _promoted_alias_head(session: str, now: float, db_path=None):
    """(live_session, seconds_since_promotion or None) when `session` is a '<root>-gN' / '-genN' boot alias whose
    generation is its root's CANONICAL head: a promoted green, whose pane the swap renames to the root. The canonical
    row names the session the seat lives in now. None for any other name, and on any read error (page as before)."""
    m = re.match(r"^(.+)-g(?:en)?(\d+)$", session or "")
    if not m:
        return None
    try:
        c = sqlite3.connect(f"file:{db_path or _registry_db_path()}?mode=ro", uri=True, timeout=3)
        try:
            row = c.execute("SELECT c.tmux_session, g.promoted_at FROM canonical c "
                            "JOIN generations g ON g.id = c.generation_id WHERE c.root = ? AND g.generation = ?",
                            [m.group(1), int(m.group(2))]).fetchone()
        finally:
            c.close()
    except Exception:  # noqa: BLE001 - unreadable DB = no signal: page as before
        return None
    if not row:
        return None
    try:
        ago = now - datetime.fromisoformat(str(row[1]).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        ago = None
    return (row[0] or session), ago


def page_seat_down(down_state: dict, seat: str, held: int, now: float,
                   first_seen_down: float, agent: str | None = None) -> bool:
    """PAGE that `seat` is down, to its escalation — never to itself. Carries the facts so the
    reader can act on one read. Throttled per seat, but NEVER latched off: a still-down seat
    pages again every DOWN_PAGE_REPEAT_S, because two alarms and then silence IS the defect.
    Paging is not delivery: the caller leaves every row PENDING. Returns True if it paged.
    A TEST seat is never paged about (it is a throwaway; its integrator watches it directly)."""
    rec = down_state.setdefault(seat, {})
    if is_test_seat(seat) or (agent and is_test_seat(agent)):
        if not rec.get("test_quiet_logged"):
            rec["test_quiet_logged"] = True
            log(f"[down-page] {seat} is a test seat: not paged")
        return False
    if _session_generation_retired(seat):
        if not rec.get("retired_quiet_logged"):
            rec["retired_quiet_logged"] = True
            log(f"[down-page] {seat} is a retired generation (the swap ended it): not paged")
        return False
    # A promoted green's boot alias: the probe reads the pane the swap is renaming. Never paged in the first minutes
    # after the promotion; after that, only when the session the canonical row names is down too.
    head = _promoted_alias_head(seat, now)
    if head:
        live, ago = head
        if ago is not None and ago < PROMOTED_ALIAS_GRACE_S:
            if not rec.get("promoted_quiet_logged"):
                rec["promoted_quiet_logged"] = True
                log(f"[down-page] {seat} was promoted {int(ago)}s ago (its pane moves to {live}): not paged")
            return False
        if live != seat and not seat_is_down(live):
            if not rec.get("promoted_quiet_logged"):
                rec["promoted_quiet_logged"] = True
                log(f"[down-page] {seat} is a promoted alias; the seat answers as {live}: not paged")
            return False
    if now - rec.get("paged_at", 0) < DOWN_PAGE_REPEAT_S:
        return False
    rec["paged_at"] = now
    down_for = _fmt_down(now - first_seen_down)
    subject = f"[DOWN] {seat}: agent process is gone, {held} message(s) held ({down_for})"
    body = (f"{seat} is DOWN: the state detector reads it stopped (no agent process running) "
            f"while its tmux pane is still alive, typically at a shell prompt.\n"
            f"Down for: {down_for} (first seen by the router at "
            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(first_seen_down))}).\n"
            f"Held messages for {seat}: {held} — all still PENDING, nothing acknowledged; "
            f"they are retried the moment it answers again.\n"
            f"Nudges to a DOWN seat type into its SHELL, so do not nudge it.\n"
            f"{_identity_note(seat, agent)}"
            f"Resume, if that is the call (a person decides, not the router): clear the shell "
            f"line first (tmux send-keys -t {seat}: C-c then C-u), then send the seat's resume "
            f"command, with Enter as a SEPARATE send-keys.")
    # THE OWNER HOP IS UNCONDITIONAL: a delivery that looks healthy is not evidence anyone
    # heard it. Fatigue is controlled by deduping the CHANNEL on the condition, never by
    # weakening the hop. NO broad except around escalation_targets: an ABSENT seam and a
    # BROKEN contract are distinct states, both named to the owner rather than swallowed.
    seam_error = None
    try:
        chain = list(escalation_targets(seat))
    except EscalationSeamUnavailable as e:
        seam_error = f"the escalation seam is unavailable — {e}"
        chain = []
        log(f"[down-page] escalation seam unavailable for {seat}: {e}")
    except EscalationSeamBroken as e:
        seam_error = f"the escalation seam is BROKEN (contract mismatch) — {e}"
        chain = []
        log(f"[down-page] escalation seam broken for {seat}: {e}")
    except Exception as e:  # noqa: BLE001 — the seam RAISED at runtime (an unreadable DB, say).
        # Arity is asserted at import and the return shape raises EscalationSeamBroken above,
        # so neither lands here; escalation must never require a working seam to reach the owner.
        seam_error = f"the escalation seam RAISED at runtime — {e!r}"
        chain = []
        log(f"[down-page] escalation seam raised for {seat}: {e!r}")
    agent_hops = [t for t in chain if t != OWNER_CHANNEL]
    failures = []
    for to in agent_hops:
        try:
            _send_page(to, subject, body)
        except Exception as e:  # noqa: BLE001 — a dead hop is one MORE reason to reach the owner
            failures.append(f"{to}: {e}")
            log(f"[down-page] send to {to} failed for {seat}: {e}")
    fingerprint = f"down:{seat}:{int(first_seen_down)}"
    last = rec.get("owner_paged_at", 0) if rec.get("owner_fingerprint") == fingerprint else 0
    if now - last >= OWNER_DEDUP_S:
        owner_body = body
        if seam_error:
            owner_body += (f"\n\nESCALATION FAILURE: {seam_error}\nNobody else could be told: "
                           f"the router cannot resolve WHO owns {seat} until that is fixed.")
        elif failures:
            owner_body += (f"\n\nThe agent hop FAILED ({'; '.join(failures)}) — you may be "
                           f"the only one who knows.")
        elif agent_hops:
            owner_body += (f"\n\nAlso told: {', '.join(agent_hops)}. You are told regardless, "
                           f"because a delivery that looks healthy is not evidence anyone "
                           f"heard it.")
        try:
            _send_page(OWNER_CHANNEL, subject, owner_body)
            rec["owner_paged_at"] = now
            rec["owner_fingerprint"] = fingerprint
        except Exception as e:  # noqa: BLE001
            log(f"[down-page] terminal hop failed for {seat}: {e}")
    return True


def note_detector_health(down_state: dict, probed: int, errored: int, now: float,
                         last_error: str | None) -> bool:
    """Track whether the DOWN detector itself is working, and page ONCE when it is not.

    A cycle counts as BLIND only when it probed at least one seat and EVERY probe errored: one
    seat's probe failing is a seat problem, not a detector outage, and must never page. After
    DOWN_DETECTOR_BLIND_CYCLES consecutive blind cycles, one page — to gm and the owner channel,
    naming the error — says the detector is blind. One page about the DETECTOR, never one per
    seat. Throttled like every other page and never latched off. Returns True if it paged."""
    rec = down_state.setdefault(DETECTOR_KEY, {})
    blind = probed > 0 and errored >= probed
    if not blind:
        rec["consecutive"] = 0
        return False
    rec["consecutive"] = rec.get("consecutive", 0) + 1
    rec["last_error"] = last_error or rec.get("last_error")
    if rec["consecutive"] < DOWN_DETECTOR_BLIND_CYCLES:
        return False
    if now - rec.get("paged_at", 0) < DOWN_PAGE_REPEAT_S:
        return False
    rec["paged_at"] = now
    subject = (f"[DOWN-DETECTOR BLIND] agent-status unreadable for "
               f"{rec['consecutive']} consecutive router cycles")
    body = (f"The router's DOWN probe cannot read the state detector: every one of "
            f"{probed} probe(s) errored, for {rec['consecutive']} consecutive cycles.\n"
            f"Last error: {rec.get('last_error')}\n"
            f"CONSEQUENCE: while the detector is blind the router CANNOT tell a DOWN seat from "
            f"a busy one, so it falls back to holding mail silently. Mail is queued, not lost.\n"
            f"This is ONE page about the detector, not one per seat, by design.\n"
            f"Check: python3 scripts/agent-status.py <any-seat>")
    for to in ["gm", OWNER_CHANNEL]:
        try:
            _send_page(to, subject, body)
        except Exception as e:  # noqa: BLE001 — the terminal hop is last, never swallowed
            log(f"[down-detector] send to {to} failed: {e}")
    return True


def load_holds() -> dict:
    """Durable state, with a one-time migration from the legacy /tmp path. The
    durable file WINS when both exist (it is the newer writer); the legacy file is
    read only to carry in-flight escalation counters across the move."""
    try:
        return json.loads(HOLD_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        pass
    try:
        legacy = json.loads(HOLD_FILE_LEGACY.read_text())
        log(f"hold-state migrated from {HOLD_FILE_LEGACY} "
            f"({len(legacy)} buckets, in-flight counters preserved)")
        return legacy
    except (OSError, json.JSONDecodeError, NameError):
        return {}


def save_holds(h: dict, now: float = None):
    """Persist, pruning per-message records untouched for HOLD_MSG_TTL_S so the
    per-message ledger cannot grow without bound."""
    now = time.time() if now is None else now
    for k in [k for k, r in h.items() if k.startswith(_PARK_NOTICE_PREFIX)
              and now - ((r or {}).get("notified_at") or 0) > PARK_NOTICE_EPISODE_S]:
        h.pop(k, None)
    for rec in h.values():
        msgs = rec.get("msgs") if isinstance(rec, dict) else None
        if isinstance(msgs, dict):
            for mid in [m for m, r in msgs.items()
                        if now - (r.get("seen_at") or 0) > HOLD_MSG_TTL_S]:
                msgs.pop(mid, None)
    HOLD_FILE.parent.mkdir(parents=True, exist_ok=True)
    HOLD_FILE.write_text(json.dumps(h))


def _msg_age_s(msg, now) -> float:
    """Seconds since the row was created (0 on any parse error)."""
    try:
        from datetime import datetime, timezone
        ts = msg.get("created_at") or ""
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, now - dt.timestamp())
    except (ValueError, TypeError, AttributeError):
        return 0.0


# --- #15 parked-idle breathe exemption (DEC-1787044999, starvation leg 3) ----
# An ordinary row to a PARKED-IDLE agent waits the full 600s breathe window
# even though nothing is breathing: no human (unattached), no draft (composer
# empty), no Stops for the drain hook (parked = no turns), and the beat serves
# held rows only. v3 baseline: 79 breathe holds since 08-17, row-age p90 3034s,
# max 5128s, ~72% unattached. Floor is DELIBERATELY its own constant: it must
# never be coupled to the drain hook's (numerically equal) age-gate.
PARKED_IDLE_FLOOR_S = 120
PARKED_IDLE_STATES = ("idle", "parked")
PARKED_EXEMPT_ARMED = os.environ.get("PARKED_IDLE_EXEMPT_ARMED") == "1"
PARKED_EXEMPT_SENTINEL = os.path.expanduser("~/runtime/PARKED_EXEMPT_DISABLED")


def parked_idle_exempt(*, attached, idle_secs, state, composer,
                       floor_s=PARKED_IDLE_FLOOR_S):
    """Is this target parked-idle enough to skip the breathe window?
    Returns (ok, reason). Pure over delivery-time detector values (B1).

    Three-valued composer rule (gm ruling, verbatim): ghost-only DELIVERS
    (ghosts are CLI suggestions the operator never typed; they evaporate on input);
    typed text BLOCKS (a parked pane can hold his draft — live ob case);
    INDETERMINATE BLOCKS (fail-closed on the CLASSIFICATION, not the ghost:
    when we cannot tell ghost from typed, assume typed)."""
    if attached:
        return False, "attached"
    if idle_secs < floor_s:
        return False, "below_floor"
    if state not in PARKED_IDLE_STATES:
        return False, f"state:{state}"
    if composer is None:
        return False, "composer_indeterminate"
    if (composer.get("composer_text") or "").strip():
        return False, "composer_typed"
    return True, "parked_idle"


def _composer_class(composer) -> str:
    """Three-valued composer classification, rendered for the soak scorecard:
    indeterminate | typed | ghost | empty. 'typed' wins over a simultaneous
    ghost (fail-closed toward the operator's draft)."""
    if not isinstance(composer, dict):
        return "indeterminate"
    if (composer.get("composer_text") or "").strip():
        return "typed"
    if (composer.get("composer_ghost") or "").strip():
        return "ghost"
    return "empty"


def _parked_fields(probe) -> str:
    """Predicate state for the [parked-exempt*] log lines (v3 msg_23fed0a7):
    turns the soak from 'matching proven' into 'PREDICATE proven'. A shadow
    line reporting attached!=0 / composer=typed / a non-idle state is a
    DO-NOT-ARM canary on this build. Never raises — absent fields render
    as '?' so the scorecard reports UNPROVEN instead of silently passing."""
    probe = probe if isinstance(probe, dict) else {}
    att = probe.get("attached", "?")
    state = probe.get("state", "?")
    idle = probe.get("idle_secs")
    idle_s = f"{int(idle)}s" if isinstance(idle, (int, float)) else "?"
    return (f"attached={att} composer={_composer_class(probe.get('composer'))} "
            f"state={state} idle={idle_s}")


def _real_parked_probe(session: str) -> dict:
    """Delivery-time detector probe (the _real_* seam). Any failure yields
    composer=None => INDETERMINATE => the predicate blocks. Never raises."""
    out = {"attached": 1, "idle_secs": 0.0, "state": "unknown", "composer": None}
    try:
        import importlib
        A = importlib.import_module("agent-status")
        st = A.get_agent_status(session) or {}
        out["state"] = st.get("state") or "unknown"
    except Exception:
        return out
    try:
        info = session_info().get(session)
        if info:
            out["attached"], out["idle_secs"] = int(info[0]), float(info[1])
    except Exception:
        return out
    try:
        raw = tmux("capture-pane", "-t", session, "-p", "-e").stdout or ""
        if not raw.strip():
            return out                      # unreadable/dead pane => INDETERMINATE
        raw_lines = raw.splitlines()
        stripped = [A.strip_ansi(l) for l in raw_lines]
        chrome = A._find_chrome(stripped, raw_lines)
        if chrome is not None:
            out["composer"] = {"composer_text": chrome.get("composer_text") or "",
                               "composer_ghost": chrome.get("composer_ghost") or ""}
    except Exception:
        out["composer"] = None
    return out


# Leg-4 act (2), gm msg_c74d3ae3: escalation must TERMINATE. After this many
# SLA escalations without delivery the row is dead-lettered and the sender is
# told ONCE — an escalation that repeats forever (34h, every 30min, on gm's own
# HIGH row) trains everyone to ignore escalations, which is worse than silence.
HOLD_ESCALATE_MAX = 3
HOLD_MSG_TTL_S = 7 * 24 * 3600   # prune per-message escalation records after a week
# Park notices are per TARGET EPISODE, not per router run (gm msg_e9a921fe ruling (3),
# 2026-09-16): one stuck target used to send the sender a fresh [PARKED] notice on every
# run that capped another row. An episode opens at the first notice for (sender, target)
# and closes when a row to that target DELIVERS (close_park_episode) — this is only the
# fallback so a never-delivering target cannot silence its sender forever.
PARK_NOTICE_EPISODE_S = 48 * 3600
_PARK_NOTICE_PREFIX = "parknotice|"

# gm bind (a): an ABSOLUTE age floor, INDEPENDENT of HOLD_ESCALATE_MAX — no
# future tuning of the escalation cap can ever let dead-lettering reach a
# young row (the 3 fresh rows to real agents must stay untouched by rule,
# not merely by arithmetic).
DEAD_LETTER_MIN_AGE_S = 3600

# gm bind: ONE summary per (sender, TARGET-CLASS), never per row — 31
# individual notices would be noise ABOUT noise on the very surface we are
# de-noising. Act-3 REPLACED the local map here with the shared classifier: the
# router and msg_store must never carry two dialects of "what is this target"
# (the P2-4 shared-walk lesson).
# gm's own HIGH row: must read as RE-ROUTED, never as work dropped.
DEAD_LETTER_REASON_OVERRIDE = {
    "msg_demo0002_0000002":
        "dead-lettered: re-commissioned to orchestra-builder per msg_c74d3ae3",
}


def _classify_target(target: str) -> dict:
    """Load the shared classifier BY PATH, not by import name: the cron context
    (`python3 scripts/message-router.py`) and the test context have different
    sys.path shapes, and an ImportError here would silently fail-close the whole
    class — the exact way leg-3's probe died while its shadow soaked green."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_addressability", str(Path(__file__).resolve().parent / "addressability.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.classify(target, log=log)


def target_class(target: str) -> str:
    """Addressability class of a delivery target, from the SHARED classifier.
    Fails open to 'agent': on the delivery side an unclassifiable target must
    behave exactly as it did before this change, never crash the sweep."""
    try:
        return _classify_target(target).get("kind") or "agent"
    except Exception as e:  # noqa: BLE001
        log(f"[addressability-classifier-error] target_class({target!r}): "
            f"{type(e).__name__}: {e} — defaulting to agent")
        return "agent"


def flush_dead_letter_notices(batch, send_fn=None) -> int:
    """ONE summary per (sender, target-class). Returns notices sent."""
    n = 0
    for (sender, cls), ids in sorted((batch or {}).items()):
        # gm msg_86bcc168 item 5: termination now PARKS (row still pending, retried on
        # the target's next idle cycle), never destroys — tonight 10 live rows to idle
        # seats were dead-lettered on a mis-read not-idle. Tell the sender the truth.
        text = (f"[PARKED] {len(ids)} message(s) you sent to {cls} target(s) hit the SLA "
                f"escalation cap without delivery and are now PARKED: still pending in "
                f"msg_store, escalation stopped, delivery retried automatically on the "
                f"target's next idle cycle (the 48h stale expiry still applies). IDs: "
                f"{', '.join(sorted(ids))}. If the target is a {cls} that can never be "
                f"idle, re-address to a live agent; otherwise nothing to do.")
        (send_fn or _default_dead_letter_notify)(sender, text)
        n += 1
    return n


def _default_dead_letter(msg_id: str, reason: str) -> bool:
    try:
        return bool(MessageStore().dead_letter(msg_id, reason))
    except Exception as e:  # noqa: BLE001 — never let disposition break the sweep
        log(f"dead-letter failed for {msg_id}: {e}")
        return False


def _default_dead_letter_notify(sender: str, text: str) -> None:
    try:
        MessageStore().send(from_agent="message-router", to_agent=sender,
                            type="message", priority="medium",
                            subject="[PARKED] message hit the SLA cap; still pending, retried on idle",
                            body=text)
    except Exception as e:  # noqa: BLE001
        log(f"park notify failed for {sender}: {e}")


def _default_park(msg_id: str, reason: str) -> bool:
    """PARK disposition (gm msg_86bcc168 item 5): the row stays status='pending' (so the
    normal delivery loop keeps retrying it whenever the target reads idle); only a
    metadata breadcrumb records that escalation was stopped and why. Best-effort."""
    try:
        MessageStore().stamp_metadata(msg_id, router_parked_at=now_iso(),
                                      router_parked_reason=reason)
        return True
    except Exception as e:  # noqa: BLE001 — never let disposition break the sweep
        log(f"park stamp failed for {msg_id}: {e}")
        return False


def _registry_db_path() -> str:
    return str(ORCHESTRA_DIR / "state" / "orchestra-registry.db")


def is_service_target(agent: str, cache: dict | None = None, db_path=None) -> bool:
    """True when `agent`'s LINEAGE runtime is 'service'.

    A service seat has no agent CLI in its pane (for example a shell an operator reaches over
    SSH that reads its mail from msg_store itself). Typing into its pane would land in a
    shell, and the not-idle hold path would read 'no agent process' as an outage and keep
    escalating. Its rows stay PENDING for their own reader and age out at 48 h like any
    other row.

    Read-only, once per agent per cycle (`cache`). FAIL-OPEN to False (normal delivery) on
    any read error: a DB hiccup must never silently stop delivery to a real agent."""
    if cache is not None and agent in cache:
        return cache[agent]
    svc = False
    try:
        import sqlite3 as _sq
        dbp = db_path or _registry_db_path()
        con = _sq.connect(f"file:{dbp}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT runtime FROM lineages WHERE root=?", (agent,)).fetchone()
        finally:
            con.close()
        svc = bool(row) and row[0] == "service"
    except Exception:  # noqa: BLE001 - fail-open, see docstring
        svc = False
    if cache is not None:
        cache[agent] = svc
    return svc


def _target_rotated_within(session: str, now: float, window_s: float = 900) -> bool:
    """True iff the target's canonical seat had a generation PROMOTED within window_s
    (gm msg_86bcc168 item 5: never terminate mail within 15 min of a rotation of the
    target — the successor is still hydrating/reading back and its pane/hook state is
    in flux). Address canonical: a '<seat>-gN' / '-genN' alias maps to its root. Reads
    state/orchestra-registry.db generations.promoted_at (UTC ISO). Fails open False."""
    try:
        root = re.sub(r"-g(?:en)?\d+$", "", session or "")
        if not root:
            return False
        c = sqlite3.connect(f"file:{_registry_db_path()}?mode=ro", uri=True, timeout=3)
        try:
            row = c.execute("SELECT MAX(promoted_at) FROM generations WHERE root=? "
                            "AND promoted_at IS NOT NULL", [root]).fetchone()
        finally:
            c.close()
        if not row or not row[0]:
            return False
        ts = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = now - ts.timestamp()
        return 0 <= age <= window_s     # a promotion "in the future" of `now` is no signal
    except Exception:  # noqa: BLE001 — unreadable DB = no signal, never crash the sweep
        return False


def _is_internal_durable_hold(msg):
    """BG hydrate (and kin) is durable-consume-by-hook plumbing: the recipient
    reads the row from its db (green_boot_probe.collect_ingested_artifact / its
    boot hook), so 'could not INJECT the busy pane' is NOT a stranding and must
    NEVER telegram-escalate to the operator or dead-letter. Identified by the lineage
    daemon's hydrate source/type/sender (any one suffices — belt-and-suspenders).
    (gm-g44 2026-09-05: first-real-BG-arm hydrate deltas to a not-idle green were
    escalating to the operator's Telegram every SLA window — a notification leak, not a
    real strand; the green was hydrated fine off the durable db rows.)"""
    return (msg.get("source") == "bg-hydrate"
            or msg.get("type") == "lineage_hydrate"
            or msg.get("from_agent") == "lineage-daemon"
            or str(msg.get("subject", "")).startswith("ORPHAN PANE:"))


def _park_episode_open(hold_state, sender, session, now) -> bool:
    rec = hold_state.get(f"{_PARK_NOTICE_PREFIX}{sender}|{session}") or {}
    at = rec.get("notified_at")
    return at is not None and 0 <= now - at < PARK_NOTICE_EPISODE_S


def close_park_episode(hold_state, session) -> int:
    """A row to `session` DELIVERED: every sender's park episode for it is over, so the
    next cap to this target tells its sender again. Returns latches cleared."""
    keys = [k for k in hold_state
            if k.startswith(_PARK_NOTICE_PREFIX) and k.endswith(f"|{session}")]
    for k in keys:
        hold_state.pop(k, None)
    return len(keys)


def note_hold(hold_state, session, msg, reason, now, queue_n=None,
              dead_letter_fn=None, notify_fn=None, dl_batch=None, park_fn=None, detail=None):
    """R2: record a held row so it is NEVER silent. (1) Throttled log: each
    (session|reason) at most once / HOLD_LOG_THROTTLE_S — a persistent hold stays
    visible without per-minute spam. (2) SLA escalation (guard-a generalized to
    the backstop): a row held past HOLD_SLA_S telegram-escalates, re-alerting no
    more than once / HOLD_ESCALATE_REPEAT_S, so a P0-class hold can't become a 7h
    black hole again. Mutates hold_state in place (caller persists)."""
    key = f"{session}|{reason}"
    rec = hold_state.get(key) or {}
    if now - rec.get("logged_at", 0) >= HOLD_LOG_THROTTLE_S:
        # #12 (msg_66d1f98d claim 1): the throttled line used to name ONLY the
        # oldest row, which read as oldest-starves-younger in gm's trace; carry
        # the recipient's queue depth so a hold is visibly whole-queue.
        depth = f", {queue_n} queued for this recipient" if queue_n else ""
        extra = f"; {detail}" if detail else ""
        log(f"HELD {session} :: {reason} (msg {msg['id']}, "
            f"age {int(_msg_age_s(msg, now))}s{depth}{extra} — not delivered this cycle)")
        rec["logged_at"] = now
    # leg-4 latent defect (a): escalation + dead-letter state is PER MESSAGE, not
    # per (session|reason) bucket. The bucket latch meant that once one row
    # terminated, every later row to the same target under the same reason could
    # never dead-letter AND stopped escalating (n >= MAX fell to the `pass` branch)
    # — it held SILENTLY forever. That trades a noisy starvation for a quiet one,
    # which is strictly worse. Log throttling stays per bucket (that is what it is
    # for); accountability is per row.
    msgs = rec.setdefault("msgs", {})
    mrec = msgs.get(msg["id"])
    if mrec is None:
        # Migration: the FIRST row seen in a bucket inherits the legacy bucket
        # counters, so an in-flight escalation chain is not reset to zero by the
        # move to per-message state (an immortal row is the failure mode). The
        # absolute age floor still protects young rows regardless.
        inherit = not msgs and ("escalations" in rec or "escalated_at" in rec)
        mrec = {"escalations": rec.get("escalations", 0) if inherit else 0,
                "escalated_at": rec.get("escalated_at", 0) if inherit else 0}
        msgs[msg["id"]] = mrec
    mrec["seen_at"] = now
    # Internal durable plumbing (BG hydrate) is logged for observability above but
    # NEVER the operator-escalated or dead-lettered — the recipient reads it from the db,
    # so a not-idle inject-hold is expected, not a strand.
    if _msg_age_s(msg, now) >= HOLD_SLA_S and not _is_internal_durable_hold(msg) \
            and not is_test_seat(session):        # a test seat's holds stay in the log, unescalated
        if mrec.get("parked") or mrec.get("dead_lettered"):
            hold_state[key] = rec
            return            # escalation already terminated for this row: quiet hold
        # gm msg_86bcc168 item 5 (c): within 15 min of a ROTATION of the target nothing
        # escalates, counts or terminates — the successor's pane/hook state is in flux.
        if _target_rotated_within(session, now):
            if now - rec.get("rotation_hold_logged_at", 0) >= HOLD_LOG_THROTTLE_S:
                log(f"HELD (recent-rotation) {msg['id']} -> {session}: target promoted "
                    f"within the rotation window — not escalating, not terminating")
                rec["rotation_hold_logged_at"] = now
            hold_state[key] = rec
            return
        if now - mrec.get("escalated_at", 0) >= HOLD_ESCALATE_REPEAT_S:
            n = mrec.get("escalations", 0)
            # gm bind (a): BOTH the cap AND the absolute age floor must be met.
            if n >= HOLD_ESCALATE_MAX and _msg_age_s(msg, now) >= DEAD_LETTER_MIN_AGE_S:
                # Item-d guard (fleet rule 2026-08-15): a target whose hook file
                # asserts FRESH working/waiting is a LIVE BUSY seat — its mail is
                # HELD (TTL effectively extended), never destroyed. The gm inbox
                # dead-lettered 2h of mail while gm was merely mid-long-turns.
                if _hook_says_working_fresh(session):
                    log(f"HELD (hook-working) {msg['id']} -> {session}: at "
                        f"dead-letter threshold but the target's hook asserts a "
                        f"live turn — holding, not terminating")
                    mrec["escalated_at"] = now
                    hold_state[key] = rec
                    return
                # TERMINAL for the ESCALATION LOOP only (gm msg_86bcc168 item 5): PARK
                # the row — status stays pending, delivery is retried on the target's
                # next idle cycle, the sender is told once. Never dead_letter: tonight
                # 10 live rows to idle seats (7 orchestra-builder, 3 gm) were destroyed
                # on a mis-read not-idle. dead_letter_fn is kept in the signature for
                # callers/tests but is NEVER invoked from here any more.
                why = DEAD_LETTER_REASON_OVERRIDE.get(
                    msg["id"],
                    f"parked after {n} SLA escalations without delivery "
                    f"(reason: {reason}, target: {session}); still pending, retried on idle")
                hs = hook_state(session)
                evidence = (f"hook={hs[0]} age {int(now - hs[1])}s" if hs
                            else "hook=none (capture-pane path)")
                ok = (park_fn or _default_park)(msg["id"], why)
                mrec["parked"] = True
                mrec["parked_at"] = now
                log(f"PARKED {msg['id']} -> {session} :: {why} "
                    f"(escalation loop terminated; idle-read evidence: {evidence}; ok={ok})")
                sender = msg.get("from_agent")
                if sender and _park_episode_open(hold_state, sender, session, now):
                    log(f"PARK-NOTICE suppressed for {msg['id']} -> {session}: {sender}'s "
                        f"park episode for this target is open (told already; closes on "
                        f"the target's next delivery)")
                elif sender:
                    hold_state[f"{_PARK_NOTICE_PREFIX}{sender}|{session}"] = {
                        "notified_at": now, "first_msg": msg["id"]}
                    if dl_batch is not None:
                        dl_batch.setdefault(
                            (sender, target_class(session)), []).append(msg["id"])
                    elif notify_fn:
                        notify_fn(sender, f"[PARKED] {msg['id']} -> {session}: {why}")
            elif n >= HOLD_ESCALATE_MAX:
                pass          # capped but too young: hold quietly, never spam
            else:
                telegram(f"[!] Router: message to {session} HELD past SLA "
                         f"({int(_msg_age_s(msg, now) // 60)}min, reason: {reason}). "
                         f"Subject: {(msg.get('subject') or msg['id'])[:60]}")
                mrec["escalations"] = n + 1
            mrec["escalated_at"] = now
    hold_state[key] = rec


# --- No-delivery handling (fail-loud, but throttled — no notification fatigue) --

# Reasons that indicate a genuinely BROKEN lineage config a human must fix →
# these telegram-alert. unknown-address (often an out-of-band / non-tmux peer such
# as a congruence reviewer, or a typo) and no-live-head (retryable: successor still
# spawning / cross-machine head) are LOG-ONLY — they were silently queued under the
# old router too, and both still hard-expire loudly at 48h. Alerting on every such
# message each cron minute is exactly the fatigue this router is built to avoid.
# successor-ungated joins the alert set (gm-gen13's residual, msg_e5eccb58): a
# rotation gate normally passes in ~15min, so mail still waiting behind one after
# the 1h grace means the rotation is STUCK — successor failed, abandoned, or the
# supervisor died mid-gate — at exactly the moment nobody is attending. A hold
# that stops escalating is silent forever, and the 48h expiry would then destroy
# the canonical lane's mail quietly.
# canonical-not-live: the canonical pointer names a session that is not live and no live session
# carries the canonical sid, so the lane's owner is DOWN. Held, never guessed, so it must escalate
# or it would sit silently until the 48h expiry destroys it.
TELEGRAM_ALERT_REASONS = {"ambiguous-lineage", "cycle-detected", "successor-ungated",
                          "canonical-not-live"}


def load_alerts() -> dict:
    try:
        return json.loads(ALERT_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_alerts(a: dict):
    ALERT_FILE.write_text(json.dumps(a))


def handle_no_delivery(msg: dict, agent: str, reason: str, alerts: dict, now: float,
                       topology: str | None = None) -> None:
    """A message that resolved to no live target. Fail loud but THROTTLED: stay
    silent per-cycle until it's been queued >1h (transient spawn/cooldown windows
    resolve before then), then surface at most once per 6h per message. Telegram
    only for genuine lineage-config breakage (ambiguous/cycle); everything else is
    log-only (still visible, still hard-expires at 48h)."""
    try:
        raw = (msg.get("created_at") or "").strip()
        if raw and "T" not in raw:
            raw = raw.replace(" ", "T", 1)
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception:
        return
    if age < QUEUE_ALERT_AFTER_S:
        return  # transient — no noise for mail queued <1h
    last = alerts.get(msg["id"], 0)
    if now - last < QUEUE_ALERT_EVERY_S:
        return  # already surfaced this message within the throttle window
    alerts[msg["id"]] = now
    telegram_worthy = reason in TELEGRAM_ALERT_REASONS
    kind = "NEEDS-HUMAN" if telegram_worthy else "log-only"
    # leg-4 act 3: 'unknown-address' was a catch-all, so a PERMANENTLY
    # unaddressable row (a daemon, a vote slot) looked identical to a successor
    # that is merely still spawning. Name the class in the line.
    try:
        acls = target_class(agent)
    except Exception:  # noqa: BLE001
        acls = "agent"
    log(f"NO-DELIVERY ({kind}) {msg['id']} -> {agent}: {reason}, "
        f"kind={acls}, queued {age/3600:.1f}h")
    if telegram_worthy:
        subj = (msg.get("subject") or msg["id"])[:60]
        # NAME THE TOPOLOGY, do not assert a diagnosis: a warming successor during a normal
        # rotation window is not a "broken lineage config".
        if reason == "successor-ungated":
            _what = ", rotation appears STUCK"
        elif reason == "canonical-not-live":
            _what = (", the seat that OWNS this lane is DOWN: canonical names a session that is "
                     "not live, and no live session carries its id"
                     + (f" — saw: {topology}" if topology else ""))
        elif topology:
            _what = f" — saw: {topology}"
        else:
            _what = ""
        telegram(
            f"⚠️ Router: mail to {agent} un-deliverable ({reason}{_what})"
            f" queued {age/3600:.1f}h. Needs a human — {subj}"
        )


def merge_forwarded_meta(store, msg_id: str, forwarded_from: str) -> None:
    """Record forwarded_from in the message metadata (provenance persists in the
    store, not just the injected text)."""
    try:
        with store._conn() as conn:
            row = conn.execute("SELECT metadata FROM messages WHERE id=?", (msg_id,)).fetchone()
            meta = {}
            if row and row[0]:
                try:
                    meta = json.loads(row[0])
                except (json.JSONDecodeError, TypeError):
                    meta = {}
            meta["forwarded_from"] = forwarded_from
            conn.execute("UPDATE messages SET metadata=? WHERE id=?", (json.dumps(meta), msg_id))
    except Exception as e:
        log(f"merge_forwarded_meta failed for {msg_id}: {e}")


# --- Main ---------------------------------------------------------------------

#: A send kicks a pass at once (msg_store.kick_router_after_send), but a kick that lands while
#: another pass holds LOCKFILE exits on the spot, and that pass already read its candidates: the
#: row then waited for the next beat (up to a minute). So a pass that ran ends by asking whether a
#: pending row arrived after it began, and if so runs once more as a FRESH process with the same
#: argv (no in-process cache carries over). Any burst of sends is one catch-up; at most
#: ROUTER_CATCHUP_MAX in a row. 0 turns catch-up off.
ROUTER_CATCHUP_MAX = int(os.environ.get("ROUTER_CATCHUP_MAX", "2"))


def _cpu_seconds() -> float:
    import resource
    own = resource.getrusage(resource.RUSAGE_SELF)
    kids = resource.getrusage(resource.RUSAGE_CHILDREN)
    return own.ru_utime + own.ru_stime + kids.ru_utime + kids.ru_stime


def pending_since(conn, since_iso: str) -> int:
    """Pending rows created after since_iso (msg_store writes created_at as UTC isoformat)."""
    return conn.execute("SELECT COUNT(*) FROM messages WHERE status='pending' AND created_at > ?",
                        (since_iso,)).fetchone()[0]


def finish_pass(ran, started_iso, wall0, cpu0, *, store=None, execve=None, env=None):
    """Log one PASS line, then re-exec once more if mail arrived during the pass."""
    if not ran:
        return None
    env = os.environ if env is None else env
    depth = int(env.get("ROUTER_CATCHUP_DEPTH") or 0)
    try:
        store = store or MessageStore()
        with store._conn() as conn:
            fresh = pending_since(conn, started_iso)
    except Exception as e:  # noqa: BLE001 — the beat stays the backstop
        log(f"[catchup] pending check failed (non-fatal): {e}")
        fresh = 0
    again = bool(fresh) and depth < ROUTER_CATCHUP_MAX
    log(f"PASS wall={time.monotonic() - wall0:.1f}s cpu={_cpu_seconds() - cpu0:.2f}s "
        f"depth={depth} new_pending={fresh}{' -> catch-up pass' if again else ''}")
    if not again:
        return False
    sys.stdout.flush()
    sys.stderr.flush()
    (execve or os.execve)(sys.executable, [sys.executable, *sys.argv],
                          {**env, "ROUTER_CATCHUP_DEPTH": str(depth + 1)})
    return True


# Delivery model: see docs/DELIVERY.md
def main():
    # Lock (stale after 5 min)
    if LOCKFILE.exists():
        try:
            if time.time() - LOCKFILE.stat().st_mtime < 300:
                return False
        except OSError:
            pass
    LOCKFILE.write_text(str(os.getpid()))

    try:
        load_env_telegram()
        store = MessageStore()

        with store._conn() as conn:
            # Expire stale pending (no month-old mail-bombs on enable)
            cur = conn.execute(
                "UPDATE messages SET status='expired', error='router: stale (>48h) at delivery time' "
                "WHERE status='pending' AND created_at < datetime('now', ?)",
                (f"-{STALE_HOURS} hours",),
            )
            if cur.rowcount:
                log(f"expired {cur.rowcount} stale pending messages")
            # Sweep crashed deliveries back to pending (claim() sets 'processing')
            conn.execute(
                "UPDATE messages SET status='pending' "
                "WHERE status='processing' AND attempted_at < datetime('now','-10 minutes')"
            )

        sessions = live_sessions()
        sess_info = session_info()
        client_age = client_presence()   # one `tmux list-clients` per cycle
        cooldowns = load_cooldowns()
        alerts = load_alerts()
        hold_state = load_holds()      # R2: throttled hold-log + SLA-escalate state
        # DOWN-seat anchors + page throttle, persisted beside the holds so an outage's age
        # survives router restarts (a fresh anchor every cycle would page forever claiming
        # '0m down').
        down_state = load_downs()
        meta = load_agent_meta()
        # Recipient status for the charter bumper's bootstrap exemption
        # (provisioning newborns are being oriented, not dispatched).
        try:
            _reg_agents = (load_registry() or {}).get("agents", {})
        except Exception:
            _reg_agents = {}
        load_test_seats()
        now = time.time()

        # Self-cleanup pass: clear OUR OWN stuck [MSG] injections (swallowed
        # Enter left text in the input box, which freezes all delivery to that
        # agent via the typed-text guard). Skip attached sessions — if the operator is
        # watching, he may be mid-read; the stuck line waits.
        for sess in sessions:
            if sess in INFRA:
                continue
            attached, _ = sess_info.get(sess, (0, 1e9))
            if attached > 0:
                continue
            if headless_seat_for(sess):
                continue          # no composer in a headless seat's pane: nothing to clean up
            # #1b: resolve the session's runtime so cleanup finds OUR stuck line
            # by the right prompt_char, by the same rule as delivery (routing_runtime:
            # a declared runtime always; undeclared rows as before). Cleanup still only
            # ever clears a typed line that starts with our own '[MSG from' marker.
            _crt = routing_runtime(agent_for_session(sess, meta) or sess, meta)
            try:
                cleanup_stuck_injection(sess, store, _crt)
            except Exception as e:
                log(f"cleanup error in {sess}: {e}")
            try:
                submit_stuck_bot_nudge(sess, _crt)
            except Exception as e:
                log(f"stuck-nudge error in {sess}: {e}")

        with store._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE status='pending' "
                "ORDER BY CASE priority WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
                "WHEN 'medium' THEN 2 ELSE 3 END, created_at ASC"
            ).fetchall()
        pending = [dict(r) for r in rows]
        # #12 observability: per-recipient queue depth for hold logs
        _qdepth = {}
        for _pm in pending:
            _qdepth[_pm["to_agent"]] = _qdepth.get(_pm["to_agent"], 0) + 1

        delivered_to = set()   # keyed on RESOLVED SESSION (not to_agent) — see below
        _svc_cache = {}        # agent -> lineage runtime is 'service' (once per cycle)
        _digest_attempted = set()  # DEC-1787031444: one digest attempt per session/cycle
        _dl_batch = {}             # leg-4 act 2: (sender, target-class) -> [ids]
        # DOWN probe cache: one detector call per recipient per cycle (a stopped seat with N
        # queued rows must not cost N probes). Cleared every cycle by scope.
        _down_cache = {}
        _down_errors = []          # (session, error) per failed probe THIS cycle
        _confirms = []             # confirm_processing futures, drained before the pass ends
        _just_woken = set()        # sessions a parked-seat wake reopened THIS pass
        _wake_sess, _wake_rows, _wake_root_of, _wake_verdict = {}, {}, {}, {}
        _wake_done_roots, _wake_starts = set(), [0]
        _wake_marks = parked_resume.marked_roots()   # roots to forget once they take mail

        def _note_wake_failure(root, st, msg, agent):
            info = (st or {}).get("info") or {}
            log(f"PARKED {root} :: wake FAILED {info} — rows stay pending, retry after backoff")
            if parked_resume.should_alarm(root):
                try:
                    _send_page("gm", f"parked seat {root} did not wake",
                               f"Mail {msg['id']} from {msg['from_agent']} is waiting for {agent}, which is "
                               f"parked. The resume helper failed: {json.dumps(info)}. The row stays pending; "
                               f"the wake is retried every {int(parked_resume.BACKOFF_S)} s. This alarm is "
                               f"sent once until the seat takes mail again.")
                except Exception as e:  # noqa: BLE001 — the log line is the record
                    log(f"PARKED {root} :: gm alarm failed: {e}")

        def _took_mail(agent, session):
            """A parked seat took mail, however it came back: its wake record and alarm episode end."""
            if _wake_marks:
                for _wr in parked_resume.root_candidates(agent, session, meta) & _wake_marks:
                    _wake_marks.discard(_wr)
                    parked_resume.forget(_wr)

        def _rows():
            """Every pending row, then the rows that waited on a parked-seat wake (bounded wait)."""
            yield from pending
            if not _wake_rows:
                return
            parked_resume.wait_for(list(_wake_rows), parked_resume.WAKE_WAIT_S)
            for _root, _rs in list(_wake_rows.items()):
                _k, _st = parked_resume.wake_status(_root)
                _wake_verdict[_root] = (_k if _k != "running" else "later", _st)
                yield from _rs

        for msg in _rows():
            agent = msg["to_agent"]

            # §9.6-B.4 envelope lint (DEC-1787032722): FLAG-ONLY — log + stamp,
            # zero effect on anything below (no reorder/hold/deprioritize v1).
            try:
                _missing = envelope_lint(msg)
                if _missing:
                    log(f"[envelope-lint] drive-class {msg['id']} from "
                        f"{msg['from_agent']} missing: {_missing} (flag-only)")
                    store.stamp_metadata(msg["id"], envelope_missing=_missing,
                                         envelope_linted_at=now_iso())
            except Exception as e:
                log(f"[envelope-lint] non-fatal error on {msg.get('id')}: {e}")

            # G1 CHARTER BUMPER (the operator directive 2026-08-19, envelope_lint v2):
            # off-charter drive-class mail is HELD, loudly — stamped + logged,
            # row stays pending and visible, never dropped. Opt-in per lane
            # (no charter file -> untouched). Fail-open on gate errors: a
            # broken bumper must never become a fleet-wide mail outage.
            try:
                # BOOTSTRAP EXEMPTION: a provisioning recipient is being
                # ORIENTED — its spawn orders are task_request with no lane tag,
                # so its own not-yet-known charter must not hold them (ob's
                # lived bug, msg_6c15fe27). Only EXPLICIT provisioning/spawning
                # status exempts — an established agent with an unset status is
                # NOT exempted (that would silently disable the gate).
                _rstat = (_reg_agents.get(agent) or {}).get("status")
                _prov = _rstat in _UNGATED_STATUSES
                _hold = charter_gate(msg, load_charter(agent),
                                     recipient_provisioning=_prov)
                if _hold == "already-held":
                    continue
                if _hold:
                    log(f"[charter-gate] HELD {msg['id']} from "
                        f"{msg['from_agent']} to {agent}: {_hold}")
                    store.stamp_metadata(msg["id"], charter_held_at=now_iso(),
                                         charter_hold_reason=_hold)
                    continue
            except Exception as e:
                log(f"[charter-gate] non-fatal error on {msg.get('id')}: {e} "
                    f"— delivering (fail-open)")

            # Lineage-aware resolution: address -> live-head session (or None).
            session, forwarded_from, reason = resolve_delivery_target(agent, sessions, meta)
            # PARKED SEAT: the memory ceiling closed its session (or is closing it) and left a parked
            # file. Mail must not wait for a pane that does not exist. The wake is a detached runner
            # (scripts/parked_resume.py, one per root), so a parked seat never stalls other mail: its rows
            # are set aside, the pass waits at most WAKE_WAIT_S for its wakes, and a woken seat gets its
            # mail as its first prompt (a later wake: the next pass). A failed wake keeps the rows PENDING,
            # never dead-lettered, tells gm once per episode, and is not retried for BACKOFF_S.
            if session is None or session not in sessions:
                _wk_root = _wake_root_of.get(msg["id"]) or parked_resume.parked_root_for(agent, meta)
                if _wk_root and not (msg.get("subject") or "").strip() and not (msg.get("body") or "").strip():
                    _wk_root = None        # an empty notification never wakes a seat; it waits like before
                if _wk_root and _wk_root not in _wake_verdict:
                    if _wk_root not in _wake_rows:      # first row for this root in this pass
                        _wake_sess[_wk_root] = parked_resume.parked_session(_wk_root) or _wk_root
                        _wk_kind, _wk_st = parked_resume.wake_status(_wk_root)
                        # A parked file exists and the seat is not live, so a finished "ok" or "dead"
                        # record belongs to an EARLIER park: a fresh wake (the helper is idempotent).
                        if _wk_kind == "running":
                            _wake_verdict[_wk_root] = ("later", _wk_st)    # an earlier pass's wake
                        elif _wk_kind == "failed" and parked_resume.in_backoff(_wk_st):
                            if not parked_resume.alarm_open(_wk_root):
                                _note_wake_failure(_wk_root, _wk_st, msg, agent)   # ended after its pass
                            _wake_verdict[_wk_root] = ("backoff", _wk_st)
                        elif _wake_starts[0] >= parked_resume.MAX_STARTS_PER_PASS:
                            _wake_verdict[_wk_root] = ("later", None)
                        else:
                            if _wk_kind == "failed":
                                _note_wake_failure(_wk_root, _wk_st, msg, agent)
                            _wake_starts[0] += 1
                            if parked_resume.start_wake(_wk_root, msg["id"]):
                                log(f"PARKED {_wk_root} :: waking for {msg['id']} (detached runner)")
                            else:
                                _wake_verdict[_wk_root] = ("failed", {"info": {"error": "runner did not start"}})
                    if _wk_root not in _wake_verdict:
                        _wake_root_of[msg["id"]] = _wk_root
                        _wake_rows.setdefault(_wk_root, []).append(msg)
                        continue
                if _wk_root:
                    _wk_kind, _wk_st = _wake_verdict[_wk_root]
                    if _wk_kind == "dead":
                        if _wk_root not in _wake_done_roots:
                            _wake_done_roots.add(_wk_root)
                            parked_resume.forget(_wk_root)
                        _wk_root = None             # not parked and no session: a dead seat, as before
                    elif _wk_kind != "ok":
                        if _wk_kind == "failed" and _wk_root not in _wake_done_roots:
                            _wake_done_roots.add(_wk_root)
                            _note_wake_failure(_wk_root, _wk_st, msg, agent)
                        continue                    # rows stay pending: backoff, or the next pass
                    else:
                        if _wk_root not in _wake_done_roots:
                            _wake_done_roots.add(_wk_root)
                            log(f"PARKED {_wk_root} :: woke ({(_wk_st or {}).get('info')})")
                            sessions = live_sessions()
                            sess_info = session_info()
                        session, forwarded_from, reason = resolve_delivery_target(agent, sessions, meta)
                        _wk_sess = _wake_sess.get(_wk_root) or _wk_root
                        if (session is None or session not in sessions) and _wk_sess in sessions:
                            # The projection still names the session dead: the helper reopened it
                            # under the parked file's name, which is the canonical root's session.
                            session, forwarded_from, reason = (
                                _wk_sess, (agent if agent != _wk_sess else None), "parked-resumed")
                        if session is not None and session in sessions:
                            _just_woken.add(session)
                            _wake_marks.add(_wk_root)
                            try:
                                store.stamp_metadata(msg["id"], parked_resume=(_wk_st or {}).get("info"),
                                                     parked_resumed_at=now_iso())
                            except Exception:  # noqa: BLE001
                                pass
            if session is None:
                # Not deliverable this cycle. Stays queued (never silent-dropped);
                # surfaced loud-but-throttled once >1h, telegram only for broken
                # lineage config. No per-minute spam for the routine queued state.
                handle_no_delivery(msg, agent, reason, alerts, now,
                                   topology=_describe_topology(agent, sessions, meta))
                continue
            if session in INFRA:
                continue
            if session not in sessions:
                continue  # head not running on this machine; message stays queued

            # SERVICE TARGET: a lineage whose runtime is 'service' (a shell pane by design) is
            # never typed into, and it is decided BEFORE every hold path (attached-active,
            # breathe-window, not-idle), because a note_hold escalates on its SLA too.
            # The row stays PENDING for the seat's own reader (msg_store) and ages out at 48 h.
            _svc_agent = agent_for_session(session, meta) or agent
            if is_service_target(_svc_agent, cache=_svc_cache):
                if _svc_cache.get(f"logged:{_svc_agent}") is None:
                    _svc_cache[f"logged:{_svc_agent}"] = True
                    log(f"SERVICE {session} :: held for its own reader "
                        f"(lineage runtime=service; no tmux delivery, no hold escalation) "
                        f"{_qdepth.get(agent, 1)} pending")
                continue

            # The agent's Stop hook already SHOWED this row and it is not acked yet: do not type
            # it in too. Past the grace window it is injected once as before. Before the
            # throttle, so it never spends this cycle's slot.
            _hs = hook_surfaced_defer(msg, now)
            if _hs:
                log(f"SKIP-HOOK-SURFACED {msg['id']} -> {agent}: shown by {_hs[0]}, unacked; "
                    f"injecting in {_hs[1]}s if still pending")
                continue
            _hook_release = hook_surfaced_ready(msg, now)

            # THROTTLE: key delivered_to + cooldowns on the RESOLVED SESSION.
            # After forwarding, v1-forwarded mail and v2-native mail share the same
            # session; keying on to_agent would double-inject into the head in one
            # cycle (second lands mid-render of the first). (spec round-1 fix)
            if session in delivered_to:
                continue  # one message per session per cycle
            _dn = deliver_now_waiver_for(session, msg["id"])
            _dn_waived = []
            if now - cooldowns.get(session, 0) < COOLDOWN_SECONDS:
                if not _dn:
                    continue
                _dn_waived.append("cooldown")

            # SELF-FORWARD GUARD: a reply FROM the live head addressed to its own
            # retired predecessor must not loop back into the head as self-mail.
            if forwarded_from is not None and agent_for_session(session, meta) == msg["from_agent"]:
                if store.claim(msg["id"]):
                    store.deliver(msg["id"])
                log(f"SELF-FORWARD suppressed {msg['id']}: {msg['from_agent']} -> {agent} resolves to sender's own head")
                continue

            # Empty messages are notifications, not tasks — never worth an
            # injection. Mark delivered silently (agent can query its inbox).
            if not (msg.get("subject") or "").strip() and not (msg.get("body") or "").strip():
                if store.claim(msg["id"]):
                    store.deliver(msg["id"])
                    log(f"SILENT (empty notification) {msg['id']} -> {agent}")
                continue

            # HEADLESS SEAT (scripts/headless_switch.py, Claude only, default off): the mail goes to
            # the seat's supervisor, which writes it to the warm process's stdin. The pane gates
            # below (presence, breathe window, the pane idle read, the DOWN probe, the digest) read
            # a pane that holds no composer, so they are replaced by the supervisor's own state.
            _hl_seat = headless_seat_for(session, routing_runtime(_svc_agent, meta))
            if _hl_seat:
                _hres = headless_deliver(store, msg, _hl_seat, agent, forwarded_from,
                                         deliver_now=bool(_dn))
                if _hres == "submitted":
                    cooldowns[session] = now
                    delivered_to.add(session)
                    clear_seat_down(down_state, session)
                elif _hres in ("down", "not-idle", "waiting", "held"):
                    note_hold(hold_state, session, msg, f"headless-{_hres}", now,
                              queue_n=_qdepth.get(agent), dl_batch=_dl_batch)
                continue

            # HUMAN-PRESENCE GUARD: if a tmux client is attached, the operator (or
            # someone) is watching/working in this session — an "idle" pane may
            # be an agent waiting for the human's answer mid-conversation.
            # Never interject. Also back off if the session had activity in the
            # last 10 minutes (active conversation cadence).
            attached, idle_secs = sess_info.get(session, (0, 1e9))
            # Per-runtime idle-gate: resolve the TARGET agent's runtime so an agy/Gemini
            # pane ('>') is recognized as idle, not just Claude's ❯. Resolve from the
            # resolved session's agent when a forward happened, else the addressed agent.
            # routing_runtime: a DECLARED runtime always; undeclared rows keep the old rule
            # (claude unless ROUTER_GEMINI_IDLE_ARMED), byte-identical to before.
            # Resolved here, before the breathe window, so a codex pane whose idle prompt
            # is visibly back can skip the quiet-wait (codex_idle_release). One probe per
            # row: the idle gate below reuses it for codex.
            _target_agent = agent_for_session(session, meta) or agent
            _runtime = routing_runtime(_target_agent, meta)
            _codex_idle_release = codex_idle_release(
                _runtime, agent_is_idle(session, _runtime) if _runtime == "codex" else False)
            # Presence = an attached client whose OWN input is < CLIENT_ACTIVE_TTL_S old
            # (client_presence), not session activity, which the agent's own output moves.
            _presence = attached_presence_hold(client_age, session, now)
            if _presence and msg.get("priority") != "critical" and _dn:
                _dn_waived.append("attached-active")
            elif _presence and msg.get("priority") != "critical":
                note_hold(hold_state, session, msg, "attached-active", now, queue_n=_qdepth.get(agent),
                          dl_batch=_dl_batch, detail=_presence)
                continue  # a client is actively typing: human plausibly mid-convo.
                # Past the TTL a persistent-but-idle attach no longer freezes mail
                # (2026-08-15 fix). Typed-input clobber protection is agent_is_idle.
            if session in _just_woken:
                pass   # woken from parked for this mail: no earlier turn to let breathe
            elif (idle_secs < BREATHE_WINDOW_S and not _breathe_exempt(msg) and not _hook_release
                    and not _codex_idle_release and _dn):
                _dn_waived.append("breathe-window")
            elif idle_secs < BREATHE_WINDOW_S and not _breathe_exempt(msg) and not _hook_release and not _codex_idle_release:
                # #15 leg-3: a PARKED-IDLE target has nothing breathing — skip
                # the quiet-wait. SHADOW unless armed: emit [parked-exempt-
                # shadow] beside the hold so v3 can diff shadow lines against
                # HELD::breathe-window notes before gm arms it. Kill switch:
                # ~/runtime/PARKED_EXEMPT_DISABLED (instant, no deploy).
                _pk_ok, _pk_why, _pk_probe = False, "probe_skipped", {}
                try:
                    _pk_probe = _real_parked_probe(session)
                    _pk_ok, _pk_why = parked_idle_exempt(**_pk_probe)
                except Exception as e:
                    _pk_ok, _pk_why = False, f"probe_error:{type(e).__name__}"
                _pk_armed = PARKED_EXEMPT_ARMED and not os.path.exists(PARKED_EXEMPT_SENTINEL)
                if _pk_ok and _pk_armed:
                    log(f"[parked-exempt] {session} :: delivering {msg['id']} "
                        f"({_parked_fields(_pk_probe)}) — breathe-window skipped")
                    store.stamp_metadata(msg["id"], breathe_exempt_parked_at=now_iso())
                    # fall through to the remaining guards (agent_is_idle,
                    # cooldown, once-only CAS) — nothing else is bypassed
                else:
                    if _pk_ok:
                        log(f"[parked-exempt-shadow] {session} :: WOULD deliver "
                            f"{msg['id']} ({_parked_fields(_pk_probe)}) — shadow, held")
                    note_hold(hold_state, session, msg, "breathe-window", now, queue_n=_qdepth.get(agent), dl_batch=_dl_batch)
                    continue  # recent activity — let the conversation breathe.
                # EXEMPT critical + high + §9.6 held rows: urgent/boundary mail
                # shouldn't eat the 10-min quiet-wait (the operator latency push; a held
                # row was queued FOR this turn boundary). Still idle-gated
                # (agent_is_idle below) + attach-guarded + cooldown'd + once-only.

            # Per-runtime idle-gate: _runtime was resolved above (before the breathe window).
            _idle = (_codex_idle_release if _runtime == "codex"
                    else agent_is_idle(session, _runtime))
            if not _idle:
                # DOWN BEFORE NOT-IDLE. A seat whose agent exited leaves a live pane at a shell
                # prompt: agent_is_idle says not-idle forever and the row was held silently.
                # Ask the detector — ONCE per recipient per cycle (_down_cache) — and when it
                # says the process is gone, PAGE the seat's escalation instead of holding. The
                # row stays PENDING and is retried when it answers.
                if seat_is_down(session, cache=_down_cache, errors=_down_errors):
                    _anchor = mark_seat_down(down_state, session, now)
                    if page_seat_down(down_state, session, _qdepth.get(agent, 1), now, _anchor,
                                      agent=agent):
                        log(f"DOWN {session} :: agent process gone, paged its escalation "
                            f"({_qdepth.get(agent, 1)} held, down "
                            f"{_fmt_down(now - _anchor)}) — rows stay pending")
                    continue
                # It answered: a previous outage is over, so its rows are retried normally
                # from here and a LATER outage gets a fresh anchor.
                clear_seat_down(down_state, session)
            if not _idle and _dn and _runtime == "claude" and claude_mid_turn_safe(session):
                _dn_waived.append("mid-turn")
            elif not _idle:
                # Layer B (Bug 2) SHADOW: classify live-but-unreachable holds
                # (survey/permission/stuck-composer/menu) into the would-clear
                # log. Never raises, never alters the hold. Per-episode
                # de-dup (gm msg_d4237aac): one would-clear per episode.
                reachability_probe(session, _runtime, agent, msg["id"])
                note_hold(hold_state, session, msg, "not-idle", now, queue_n=_qdepth.get(agent), dl_batch=_dl_batch)
                continue  # stays queued; retried next cycle (RCA: this was the
                # 7h-silent branch — now logged + SLA-escalated via note_hold)

            if _dn_waived:
                log(f"DELIVER-NOW {msg['id']} -> {session}: pressed by {_dn.get('by')} at "
                    f"{_dn.get('at')}; waived {', '.join(_dn_waived)}")
                try:
                    store.stamp_metadata(msg["id"], deliver_now_by=_dn.get("by"),
                                         deliver_now_waived=_dn_waived)
                except Exception:  # noqa: BLE001 — the log line is the record
                    pass

            # Idle-gate PASSED => the pane VISIBLY recovered — end any active
            # pane-reachability episode so a future re-stuck re-arms exactly
            # ONE would-clear (gm state-transition ruling msg_d4237aac).
            # Cheap no-op when no episode file exists; never sinks delivery.
            # An idle pane also ends any DOWN outage on record for it (the recovered notice
            # goes out once, and a later outage gets a fresh anchor).
            clear_seat_down(down_state, session)
            try:
                pane_reachability.note_recovered(session)
            except Exception:
                pass

            # DEC-1787031444 stale-digest gate: for a protected session whose
            # gap just opened, batch the stale backlog into ONE digest inject
            # before any single delivery. Runs at most once per session per
            # cycle; digested rows fail store.claim below when the loop reaches
            # them (delivered => not pending). Fresh rows + single-stale fall
            # through to the normal path unchanged.
            # A Deliver-now mid-turn delivery goes through the singles path only, where the
            # composer is re-checked right before the claim; the digest path injects without it.
            # A chip's press waives its own row only: the digest would paste every other stale row with it
            # (Claude gate on #848), so a row let through by a per-message waiver goes alone.
            if "mid-turn" not in _dn_waived and session not in _digest_attempted \
                    and not (_dn_waived and not deliver_now_session_wide(_dn)) \
                    and is_digest_session(session):
                _digest_attempted.add(session)
                try:
                    _dcfg = digest_config()
                    same_agent_rows = [m2 for m2 in pending
                                       if m2["to_agent"] == agent
                                       and m2["status"] == "pending"]
                    if deliver_stale_digest(
                            session, store, same_agent_rows, _dcfg,
                            inject_fn=inject,
                            shadow=DIGEST_SHADOW, runtime=_runtime) > 0:
                        cooldowns[session] = now
                        delivered_to.add(session)
                except Exception as e:  # noqa: BLE001 — digest never sinks the cycle
                    log(f"[digest] error for {session}: {e} — singles path continues")

            # Deliver now, mid-turn: look again right before claiming. Typing or a permission
            # prompt that started since the first look means hold, not paste.
            if "mid-turn" in _dn_waived and not claude_mid_turn_safe(session):
                log(f"DELIVER-NOW recheck {msg['id']} -> {session}: composer no longer safe, holding")
                note_hold(hold_state, session, msg, "not-idle", now, queue_n=_qdepth.get(agent), dl_batch=_dl_batch)
                continue

            if not store.claim(msg["id"]):
                continue  # raced with another router instance

            text = injection_text(msg, store)
            if forwarded_from is not None:
                # Provenance: stamp the ORIGINAL addressee (not immediate predecessor)
                text = f"[fwd from {forwarded_from}] " + text
                merge_forwarded_meta(store, msg["id"], forwarded_from)
                log(f"FORWARD {msg['id']}: {agent} -> {session} ({reason}, from={forwarded_from})")
            result = inject(session, text, _runtime, msg_id=msg["id"],
                            pre_paste=(lambda: claude_mid_turn_safe(session))
                            if "mid-turn" in _dn_waived else None)
            if result in ("submitted", "stuck"):
                close_park_episode(hold_state, session)   # target took mail: episode over
            if result == "submitted":
                store.deliver(msg["id"])
                cooldowns[session] = now
                delivered_to.add(session)
                _took_mail(agent, session)
                # Stage 3: confirm the agent actually started processing. On the pool: the poll takes
                # 3-20 s per seat, and inline it made a burst deliver one seat every ~6 s.
                # The before-picture is taken now: with more than CONFIRM_WORKERS queued, a worker may start late,
                # after a short reply already finished, and would see no change.
                _confirms.append(_confirm_pool().submit(_confirm_delivery, store, session, msg["id"], agent,
                                                        capture_text(session)))
            elif result == "stuck":
                # Text sits in the agent's input box; Enter wouldn't take.
                # Mark delivered (a re-pend would double-paste after the operator's
                # manual Enter submits it) and alert for the one manual step.
                store.deliver(msg["id"])
                _took_mail(agent, session)
                with store._conn() as conn:
                    conn.execute(
                        "UPDATE messages SET error='router: Enter swallowed — text left in input line, alerted the operator' WHERE id=?",
                        (msg["id"],),
                    )
                cooldowns[session] = now
                log(f"STUCK {msg['id']} -> {agent}: Enter swallowed, text left in input line")
                telegram(
                    f"⚠️ Router: message to {agent} is sitting UNSUBMITTED in its input "
                    f"line (Enter swallowed). Press Enter in that session or clear it. "
                    f"Msg: {(msg.get('subject') or msg['id'])[:60]}"
                )
            elif result == "cleared":
                # Enter swallowed, our own text cleared under the pane lock. Nothing is left in the
                # composer and nothing was delivered: re-open the row for a later tick.
                store.defer(msg["id"], error="router: Enter swallowed; own text cleared, re-queued")
                log(f"CLEARED {msg['id']} -> {agent}: Enter swallowed, own text cleared, row re-queued")
            elif result == "held":
                # Another sender held the pane: nothing was typed, so this is neither a delivery
                # nor a failure and must not use retry budget. Re-open the claimed row.
                store.defer(msg["id"], error="router: another sender held the pane; deferred")
                log(f"HELD {msg['id']} -> {agent}: another sender held the pane; row re-queued")
                if _dn_waived:
                    # Deliver now: nothing was typed (busy pane, pane lock, or the pre-paste look
                    # failed). Record the hold so the agent's page says what it is still waiting for.
                    note_hold(hold_state, session, msg, "not-idle", now, queue_n=_qdepth.get(agent), dl_batch=_dl_batch)
            else:
                store.fail(msg["id"], error="router: paste never landed after 2 attempts")
                with store._conn() as conn:
                    st = conn.execute(
                        "SELECT status, retry_count FROM messages WHERE id=?", (msg["id"],)
                    ).fetchone()
                log(f"FAILED inject {msg['id']} -> {agent} (status now {st[0]}, retries {st[1]})")
                if st and st[0] == "failed":
                    telegram(
                        f"📪 Message {msg['id']} to {agent} DEAD-LETTERED after "
                        f"{st[1]} failed deliveries. Subject: {msg.get('subject')}"
                    )

        # Every confirm started this pass finishes before the pass ends (ACKNOWLEDGED stays a pass's own line).
        for _f in _confirms:
            try:
                _f.result()
            except Exception as e:  # noqa: BLE001 — a failed confirm leaves the row delivered
                log(f"confirm error (row stays delivered): {e!r}")

        # leg-4 act 2: ONE summary per (sender, target-class) at end of cycle —
        # never one notice per dead-lettered row (gm bind).
        if _dl_batch:
            n = flush_dead_letter_notices(_dl_batch)
            log(f"dead-letter: {sum(len(v) for v in _dl_batch.values())} row(s) "
                f"terminated, {n} summary notice(s) sent")

        save_cooldowns(cooldowns)
        save_alerts(alerts)
        save_holds(hold_state)
        # Is the DOWN probe itself working? Count this cycle BEFORE persisting so a blind
        # detector pages once instead of silently restoring hold-forever. _down_cache holds
        # one entry per distinct recipient probed this cycle.
        try:
            note_detector_health(down_state, probed=len(_down_cache),
                                 errored=len({s for s, _ in _down_errors}), now=now,
                                 last_error=(_down_errors[-1][1] if _down_errors else None))
        except Exception as e:  # noqa: BLE001 — bookkeeping must never break a cycle
            log(f"[down-detector] health accounting failed (non-fatal): {e}")
        save_downs(down_state)
    finally:
        LOCKFILE.unlink(missing_ok=True)
    return True


if __name__ == "__main__":
    # DEC-1787031444 bind 2: --would-digest = shadow (log would-digest
    # composition, deliver nothing via the digest path; singles unchanged).
    DIGEST_SHADOW = "--would-digest" in sys.argv[1:]
    # Read the catch-up depth and take it OUT of the environment: mail this pass sends kicks a
    # router that inherits os.environ, and that pass must start with its own full budget.
    _depth = os.environ.pop("ROUTER_CATCHUP_DEPTH", "0")
    _pass_started = now_iso()
    _wall0, _cpu0 = time.monotonic(), _cpu_seconds()
    _ran = main()
    finish_pass(_ran, _pass_started, _wall0, _cpu0, env={**os.environ, "ROUTER_CATCHUP_DEPTH": _depth})
