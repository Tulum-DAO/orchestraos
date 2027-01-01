"""Test-run isolation for the addressability shadow log.

A test run must NEVER write into production evidence: my own pytest runs put 47
fixture lines (senders 'pm-x', 'a', 'svc') into logs/addressability-shadow.log
within minutes of the feature landing — and that log is precisely what gm reads to
decide whether arming is safe. A census polluted by test senders is worse than no
census, because it looks like data.
"""
import json
import os
import tempfile
from pathlib import Path

import pytest

# Fleet-safety belt (gm msg_bfb82953, 2026-09-16): no test may open a socket to the LIVE
# arturo-proxy :5071 -- a repo-root run POSTed fixture /finalize-call ids into the live
# proxy log and tripped the :5071 respawn guard. Autouse fixture; see hermetic_5071.py.
from hermetic_5071 import no_live_arturo_5071  # noqa: F401,E402

_TMP = Path(tempfile.gettempdir()) / "addressability-shadow-TESTS.log"
os.environ.setdefault("ADDRESSABILITY_LOG_FILE", str(_TMP))
# Same class, second seam (gm msg_7df59ba0): logs/menu-reconcile.log is the
# diagnostic evidence for the stale-card reconciler; a pytest run used to stamp
# fake REFUSED (resolve_cap/mass_loss/empty_scan) lines into it.
_TMP_RECONCILE = Path(tempfile.gettempdir()) / "menu-reconcile-TESTS.log"
os.environ.setdefault("MENU_RECONCILE_LOG_PATH", str(_TMP_RECONCILE))
# Third seam of the same class: the approval-notify escalation log.
_TMP_ESCALATION = Path(tempfile.gettempdir()) / "notify-escalation-TESTS.log"
os.environ.setdefault("NOTIFY_ESCALATION_LOG_PATH", str(_TMP_ESCALATION))
# ...and its sidecar: a cron_backstop() call without tailnet_state_path must
# never write the prod state/notify-tailnet-state.json from a test run.
_TMP_TAILNET = Path(tempfile.gettempdir()) / "notify-tailnet-TESTS.json"
os.environ.setdefault("TAILNET_NOTIFY_STATE_PATH", str(_TMP_TAILNET))
# ...and the phone's tailnet status: cron_backstop() without tailnet_status= ran the host's real
# `tailscale status`, so on a machine whose phone was off the tailnet two Telegram tests got an
# extra escalation message and failed there, while CI (no tailscale binary) passed. Under pytest
# the default runner now behaves as if tailscale were absent; status tests inject `run=`.
os.environ.setdefault("APPROVAL_NOTIFY_NO_TAILSCALE", "1")
# Fleet-safety belt (gm msg_3477cbfb, incident apr_07805db5): under ANY pytest
# run the resume path's REAL side-effect seams (msg_store send + live pane
# inject) refuse outright, so a test row naming a live agent can never deliver
# a "[DECISION ANSWERED]" digest into a real pane again. Tests exercise those
# paths through patched seams (which the guard does not touch).
os.environ.setdefault("APPROVAL_RESUME_BLOCK_REAL_SEAMS", "1")
# ...and answer telemetry: tests must not write the prod answer-telemetry.jsonl.
_TMP_ANSWER_TELEMETRY = Path(tempfile.gettempdir()) / "answer-telemetry-TESTS.jsonl"
os.environ.setdefault("ANSWER_TELEMETRY_PATH", str(_TMP_ANSWER_TELEMETRY))
# ...and the gateway's Now-tray fingerprint peek (watch_gateway._tray_fp_current): off, so no /agents or /events test
# builds a tray in the background (it reads the card store and the chat replies over loopback). Tests that want it
# set ORCHESTRA_TRAY_FP_BACKGROUND=1 with their own fenced data dir.
os.environ.setdefault("ORCHESTRA_TRAY_FP_BACKGROUND", "0")
# ...and the down-episode notes each /agents sweep writes (watch_gateway._tray_note_down): off, so a test that runs a
# sweep against an unfenced ORCH_DIR never writes the live state/away-down.json.
os.environ.setdefault("ORCHESTRA_TRAY_DOWN_NOTES", "0")
# ...and the tray's person briefs (watch_gateway._tray_briefs, contract v1.6): off, so no tray or /brief test reads the
# live obligations register through accountability.briefs once it is installed. Tests hand in a fake briefs.
os.environ.setdefault("ORCHESTRA_TRAY_BRIEFS", "0")


# --- MANDATORY prod-registry hermeticity guard (gm msg_fcb0ec90, 2026-08-31) ---
# A rotation test leaked an always_on row `seat-g2` into PROD registry.json (a
# phantom that pages pulse forever and could become a recovery/spawn target). The
# root cause: rotate_agent.REGISTRY_PATH binds to ORCHESTRA_DIR which defaults to
# the PROD checkout, so a test that drives execute_rotation writes prod even when
# run from a worktree. This guard makes the hermetic seam MANDATORY: any test that
# mutates the prod registry FAILS (naming itself), rather than silently leaking.
# Which registries: every data dir the run must not write (recorded by the repo-root conftest BEFORE it
# points the run at a temp dir), plus this development box's live fleet tree when it exists. It used to
# read ORCHESTRA_DIR here, which guarded nothing on a user's machine (orchestraos-providers, 2026-10-10).
def _prod_registries():
    from orchestra_cli.settings import protected_data_dirs
    roots = list(protected_data_dirs()) + [os.path.expanduser("~/scripts/agent-orchestra")]
    return sorted({Path(os.path.realpath(r)) / "registry.json" for r in roots})


_PROD_REGISTRIES = _prod_registries()


def _seats_snapshot():
    """{label: set of names} for every guarded data dir that exists: the agent ids in its registry.json
    and the per-seat dirs under its memory/. A test that wrongly writes a real install ADDS or REMOVES
    one of those. The split with the store fence (gm msg_456ecac3): this snapshot only sees seats come
    and go; an in-place EDIT of an existing row is caught by orchestra_cli.settings.guard_test_write,
    which refuses the write itself under pytest. Comparing names, not a whole-file hash, means a live
    fleet rewriting its own rows mid-run no longer fails an innocent test."""
    out = {}
    for p in _PROD_REGISTRIES:
        try:
            agents = json.loads(p.read_text()).get("agents") or {}
            out[f"{p} agents"] = set(agents) if isinstance(agents, dict) else set(map(str, agents))
        except (OSError, ValueError):
            pass
        mem = p.parent / "memory"
        try:
            out[f"{mem} seat dirs"] = {d.name for d in mem.iterdir() if d.is_dir()}
        except OSError:
            pass
    return out


def _seat_changes(before, after):
    """{"<label> added|removed": [names]} between two _seats_snapshot()s; empty when nothing came or went."""
    changed = {}
    for k in sorted(set(before) | set(after)):
        b, a = before.get(k, set()), after.get(k, set())
        if a - b:
            changed[f"{k} added"] = sorted(a - b)
        if b - a:
            changed[f"{k} removed"] = sorted(b - a)
    return changed


@pytest.fixture(autouse=True)
def _guard_prod_registry_unmutated():
    """Fail any test that adds or removes a seat in a real data dir (one the run must not write, or this
    box's live fleet tree): snapshot the registry agent ids + memory seat dirs before, compare after."""
    before = _seats_snapshot()
    yield
    # Guard-run context (gm msg_141aff5e): the identity reconciler runs the fleet guards on a
    # LIVE fleet where a promote / regenerator write can legitimately change registry.json
    # under the run. It declares that with ORCH_GUARD_RUN=1 and we skip the COMPARE only —
    # the guards' own DB-truth assertions still run. Normal pytest runs are unchanged.
    if os.environ.get("ORCH_GUARD_RUN") == "1":
        return
    changed = _seat_changes(before, _seats_snapshot())
    assert not changed, (
        f"HERMETICITY LEAK: this test changed the seats of a REAL data dir: {changed}. Point ORCHESTRA_DIR "
        f"(and rotate_agent.REGISTRY_PATH / ORCHESTRA_DIR-derived store paths) at a tmp sandbox. A leaked "
        f"always_on row pages pulse forever and can become a recovery target.")


# Settings › Notifications (notify_policy.py): every push in a test would otherwise read the operator's prefs.json in
# whatever data dir the run resolves, and orchestra.toml's zone, so a person's own quiet hours on the machine running
# the suite could hold a test's push. Each test gets an empty data dir and a fixed config (operator, UTC). Tests of
# notify_policy itself pass data_dir/config explicitly, or restore the real readers they captured at import.
@pytest.fixture(autouse=True)
def _notify_policy_hermetic(monkeypatch, tmp_path_factory):
    try:
        import notify_policy
    except ImportError:
        return
    empty = tmp_path_factory.mktemp("notify-prefs")
    monkeypatch.setattr(notify_policy, "_data_dir", lambda: empty)
    monkeypatch.setattr(notify_policy, "_config", lambda: {"operator": {"id": "operator", "timezone": ""}})


# The private-call marker (services/arturo/private_scope.py): the gateway's call-ended writer and page sidecar read it.
# Without this a test would read (and on a corrupt file, repair) the box's own state/arturo/private-calls.json. Each
# test gets its own empty one; a test of the marker itself sets ARTURO_PRIVATE_CALLS_FILE again.
@pytest.fixture(autouse=True)
def _private_marker_hermetic(monkeypatch, tmp_path_factory):
    monkeypatch.setenv("ARTURO_PRIVATE_CALLS_FILE", str(tmp_path_factory.mktemp("private-marker") / "private-calls.json"))
