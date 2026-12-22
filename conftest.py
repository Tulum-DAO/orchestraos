"""Worktree-isolation conftest (parity-builder-r2, R2).

`tests/parity/test_provider_parity_red.py` hardcodes the LIVE tree
(`ORCH = ~/scripts/agent-orchestra`) and does `sys.path.insert(0, ORCH/scripts)`
at module top-level, so an unaided run imports the MAIN tree's `approval_schema`
— not the code under test in this isolated worktree.

pytest imports rootdir conftest.py BEFORE collecting any test module. By
inserting THIS worktree's `scripts/` at the front of `sys.path` and importing
`approval_schema` (+ `approval_config`) here, they land in `sys.modules` first.
The test's later `from approval_schema import ApprovalStore` then resolves to
the cached worktree copy — the test's own `sys.path.insert` no longer matters
because the module is already imported.

Net effect: the RED suite runs against THIS worktree's changes while the live
tree stays untouched (isolation HARD RULE 3). No assertion is altered; this only
redirects WHICH copy of the module-under-test is exercised. Scratch DBs only.
"""
import os
import sys

# --- data-dir fence (gm msg_f0c527f4, 2026-10-10) -----------------------------------------------
# FIRST, before anything below imports a module that freezes a path at import time. Measured: on an
# installed checkout (orchestra.toml present) the suite wrote test seats, state/agent-state/*.json,
# state/tasks.db rows, cursors and locks into the operator's REAL data dir, because those tests never
# isolated it and the modules resolved it from the toml. So the whole run is pointed at a temp data
# dir and a config that does not exist, the way CI already runs. The dirs that WERE real when the run
# started are recorded in $ORCHESTRA_TEST_PROTECTED_DIRS, and the stores refuse to write under them
# from a test (orchestra_cli.settings.guard_test_write). A test that sets its own ORCHESTRA_DIR /
# ORCHESTRA_CONFIG is honoured; the environ restore below puts the run's values back after it.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from orchestra_cli import settings as _settings  # noqa: E402
import tempfile as _tempfile  # noqa: E402
import atexit as _atexit  # noqa: E402
import shutil as _shutil  # noqa: E402
import importlib.util as _ilu  # noqa: E402

# --- disk-free guard: a run that starts on a nearly full disk can fill it, and a full root disk
# takes the whole stack down. Refuse to start below ORCHESTRA_MIN_FREE_GB (default 5, 0 = off).
_spec = _ilu.spec_from_file_location(
    "_check_disk_free", os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "check_disk_free.py"))
_check_disk_free = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_check_disk_free)
try:
    _low_disk = _check_disk_free.low_disk_message()
except ValueError as _e:
    _low_disk = f"bad {_check_disk_free.ENV}: {_e}"
if _low_disk:
    sys.stderr.write(f"check_disk_free: {_low_disk}\n")
    raise SystemExit(4)

if not os.environ.get(_settings.PROTECTED_ENV):
    _real = [str(_settings.data_dir(include_env=True)), str(_settings.data_dir(include_env=False)),
             os.path.expanduser(_settings.DEFAULT_DATA_DIR)]
    os.environ[_settings.PROTECTED_ENV] = os.pathsep.join(sorted({os.path.realpath(d) for d in _real}))
_FENCE_ROOT = _tempfile.mkdtemp(prefix="orchestra-test-data-")
# Removed when this pytest process exits. Every run used to leave one behind, and gate runs in
# many worktrees piled thousands of them into the temp dir.
_atexit.register(_shutil.rmtree, _FENCE_ROOT, True)
os.environ["ORCHESTRA_DIR"] = os.environ["ORCH_DIR"] = os.path.join(_FENCE_ROOT, "data")
os.environ["ORCHESTRA_CONFIG"] = os.path.join(_FENCE_ROOT, "no-orchestra.toml")
os.makedirs(os.environ["ORCHESTRA_DIR"], exist_ok=True)
# pane_lock.py flocks live under ~/runtime/locks. A test locking pane "gm" would contend with a real
# router's lock for gm on the same box (and could hold its mail). A fresh dir per test process.
os.environ["PANE_LOCK_DIR"] = os.path.join(_FENCE_ROOT, "pane-locks")
# The end-of-call GM digest asks the live brain (the claude CLI) to write it: never from a test.
os.environ["ARTURO_GM_DIGEST"] = "0"
# Older tests send to made-up recipients on an empty fenced install; the never-existed refusal (msg_store
# UnknownRecipient) is off for them and switched on by the tests that cover it.
os.environ["UNKNOWN_RECIPIENT_REFUSE"] = "0"
# The rolling thread summary asks the live brain to write it: never from a test.
os.environ["ARTURO_THREAD_SUMMARY"] = "0"
# The gateway's typed-not-entered journal: every verified_inject writes a row before it types, and
# the NEXT gateway start reconciles leftover rows by pressing Enter in those panes. A test run must
# never leave rows where a real gateway reads them. A fresh dir per test process.
os.environ["WATCH_GATEWAY_INJECT_JOURNAL_DIR"] = os.path.join(_FENCE_ROOT, "inject-journal")
# Deferred model switches (scripts/agent_model_pending.py): a real gateway applies every pending
# row by typing into that pane, so a test run never writes where a real gateway reads.
os.environ["AGENT_MODEL_PENDING_FILE"] = os.path.join(_FENCE_ROOT, "agent-model-pending.json")
os.environ["AGENT_EFFORT_FILE"] = os.path.join(_FENCE_ROOT, "agent-efforts.json")

_WORKTREE_SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts")
sys.path.insert(0, _WORKTREE_SCRIPTS)

# Force the worktree copies into sys.modules before the test module's own
# top-level sys.path.insert(0, <live>/scripts) runs during collection.
import approval_config  # noqa: E402,F401
import approval_schema  # noqa: E402,F401

# Fail loudly if the wrong copy got cached — proves the isolation held.
assert os.path.dirname(os.path.abspath(approval_schema.__file__)) == _WORKTREE_SCRIPTS, (
    f"approval_schema resolved to {approval_schema.__file__}, "
    f"expected worktree copy under {_WORKTREE_SCRIPTS}"
)


# --- process-wide environ isolation (gm msg_596aaadb, 2026-09-16) ------------------------
# Snapshot os.environ before EVERY test and restore it after. ~20 test files write
# ORCHESTRA_DIR / HOME / *_PATH with a raw os.environ[...] = ... (not monkeypatch) and a few
# never restore; in a single-process full run those leaks redirected later tests' CLI
# subprocesses and module loads to a scratch tree (approval_get_qnr, arturo requires_bearer,
# boundary_delivery REAL resolver: green alone, red in the full run). Module-level
# setdefault()s in scripts/conftest.py run at import, before this fixture, and are kept.
import os as _os
import pytest as _pytest


@_pytest.fixture(autouse=True)
def _restore_environ_between_tests():
    saved = dict(_os.environ)
    yield
    _os.environ.clear()
    _os.environ.update(saved)


# --- the live DB is NOT a test fixture (incident 2026-10-05) ------------------------------
# `approval_config.DB_PATH` is computed at IMPORT time from ORCHESTRA_DIR, defaulting to the
# LIVE tree. So `monkeypatch.setenv("ORCHESTRA_DIR", tmp)` inside a test LOOKS like isolation
# and is not — the path was frozen before the test body ran. A test that then does
# `ApprovalStore()` with no db_path opens Shaw's live tasks.db.
#
# That is not hypothetical: it is exactly how a test in this repo ALTERed the live
# approval_requests table (an operator-gated DDL) and inserted two junk rows into the live
# ledger. The environ-isolation belt above cannot catch it, because nothing about the
# environment is wrong by the time the test runs.
#
# So the live path is refused at the sqlite layer, where the mistake actually lands. A test
# that wants a store passes `db_path=<tmp>`; there is no legitimate reason for a test to open
# the operator's live ledger.
import sqlite3 as _sqlite3

_LIVE_DB = os.path.join(os.path.expanduser("~/scripts/agent-orchestra"), "state", "tasks.db")
_real_connect = _sqlite3.connect


def _guarded_connect(database, *a, **kw):
    try:
        target = os.path.abspath(str(database).split("file:")[-1].split("?")[0])
    except Exception:            # noqa: BLE001 — a URI we cannot parse is not the live path
        target = ""
    if target == os.path.abspath(_LIVE_DB):
        raise AssertionError(
            "a test tried to open the LIVE approvals DB (" + _LIVE_DB + ").\n"
            "DB_PATH is import-time, so monkeypatching ORCHESTRA_DIR does not isolate it.\n"
            "Pass an explicit path instead:  ApprovalStore(db_path=str(tmp_path / 'tasks.db'))")
    return _real_connect(database, *a, **kw)


@_pytest.fixture(autouse=True)
def _refuse_the_live_db(monkeypatch):
    monkeypatch.setattr(_sqlite3, "connect", _guarded_connect)
    yield


# --- this machine's tailscale is not a test fixture ------------------------------------------
# scripts/public_url.py asks `tailscale serve status --json` for the address devices use. In a test
# that would read whatever this host happens to serve (an operator's box answers differently from CI).
# Default: tailscale finds nothing. A test about detection patches `detect` itself, or passes `run=`.
@_pytest.fixture(autouse=True)
def _no_host_tailscale(monkeypatch):
    try:
        from scripts import public_url as _pu
    except Exception:  # noqa: BLE001 — a checkout without it has nothing to isolate
        yield
        return
    real = _pu.detect
    monkeypatch.setattr(_pu, "detect",
                        lambda gateway_port, run=None, timeout=None: real(gateway_port, run=run) if run else [])
    yield


# --- the test runner's own process chain is not the caller (plan Task 7a) ---------------------------
# Only a person may answer a safety-gate card, and watch_gateway.apply_answer reads its own process chain to
# tell. A suite run BY an agent (a seat running pytest) would make every in-process gate answer look like that
# agent's. Default: this process's chain is a person. The tests of the check itself mark `real_caller`.
@_pytest.fixture(autouse=True)
def _answer_caller_is_a_person(request, monkeypatch):
    if request.node.get_closest_marker("real_caller") is None:
        for name in ("answer_caller", "scripts.answer_caller"):
            mod = sys.modules.get(name)
            if mod is None:
                try:
                    mod = __import__(name, fromlist=["x"])
                except Exception:  # noqa: BLE001 — a checkout without it has nothing to isolate
                    continue
            monkeypatch.setattr(mod, "self_caller", lambda _m=mod: _m.PERSON)
            if hasattr(mod, "with_runtime"):              # nor is the runtime (claude) a seat runs pytest under
                monkeypatch.setattr(mod, "with_runtime", lambda c, pid=None, proc=None: c)
    yield


def pytest_configure(config):
    config.addinivalue_line("markers", "real_caller: the test reads the real answer caller (plan Task 7a)")


# --- the operator's Claude settings are not a test fixture (2026-09-20 / 2026-10-09) ---------
# An install from a scratch clone left 12 `#orchestraos-hook` rows in an operator's real
# ~/.claude/settings.json for 19 days: every tool call of every session forked a shell for them.
# hooks/install.py refuses that write from inside pytest and from a temp checkout; this is the belt
# behind both. The tagged rows of the real file are read when the run starts and again when it
# ends: if any test added, removed or changed one, the run FAILS, whatever the tests themselves said.
import json as _json

_REAL_SETTINGS = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
_HOOK_TAG = "#orchestraos-hook"


def _tagged_rows(path=None):
    try:
        with open(path or _REAL_SETTINGS) as f:
            text = f.read()
        data = _json.loads(text) if text.strip() else {}       # empty = {}, as hooks/install.py reads it
    except FileNotFoundError:
        return ()
    except Exception as e:  # noqa: BLE001 — an unreadable file is compared as what it is
        return (("<unreadable>", type(e).__name__),)
    rows = []
    for ev, rules in ((data.get("hooks") or {}) if isinstance(data, dict) else {}).items():
        for rule in rules or []:
            for h in (rule or {}).get("hooks") or []:
                cmd = (h or {}).get("command")
                if isinstance(cmd, str) and _HOOK_TAG in cmd:
                    rows.append((ev, cmd))
    return tuple(sorted(rows))


def pytest_sessionstart(session):
    session.config._orchestra_settings_rows = _tagged_rows()


def pytest_sessionfinish(session, exitstatus):
    before = getattr(session.config, "_orchestra_settings_rows", None)
    if before is None:
        return
    after = _tagged_rows()
    if after != before:
        added = [c for _e, c in after if (_e, c) not in before]
        gone = [c for _e, c in before if (_e, c) not in after]
        tr = session.config.pluginmanager.get_plugin("terminalreporter")
        msg = ("\nFAIL: this test run changed the REAL " + _REAL_SETTINGS + " (" + _HOOK_TAG + " rows): "
               + "%d added, %d removed.\n" % (len(added), len(gone))
               + "".join("  + %s\n" % c for c in added[:5]) + "".join("  - %s\n" % c for c in gone[:5])
               + "Clean up: python3 hooks/install.py --remove  (removes only tagged rows; then re-run "
                 "`orchestra init` for a real install). A test must set CLAUDE_CONFIG_DIR to a tmp dir.\n")
        if tr is not None:
            tr.write_line(msg, red=True)
        else:
            print(msg)
        session.exitstatus = _pytest.ExitCode.TESTS_FAILED


# --- no real seat from a test (a stray test once left a real `claude` running in a tmux session) ----------------
# Every process a test starts goes through subprocess.Popen (asyncio's too): scripts/seat_launch_guard.py refuses the
# real `claude` and a `tmux new-session` on the real tmux server, for the whole run.
import seat_launch_guard as _seat_launch_guard  # noqa: E402

_seat_launch_guard.install()
