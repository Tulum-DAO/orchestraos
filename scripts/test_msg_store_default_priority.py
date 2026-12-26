"""`msg_store.py send` with no --priority takes [messages] default_priority from orchestra.toml
($ORCHESTRA_MSG_DEFAULT_PRIORITY overrides), else medium. An explicit --priority always wins.
gm msg_5f27cad7 (12-26): one install sets "high" on Shaw's 11-20 ruling; OSS installs stay at medium."""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import msg_store as ms  # noqa: E402
from orchestra_cli import settings as S  # noqa: E402

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, conversation_id TEXT, task_id TEXT, parent_id TEXT,
    type TEXT NOT NULL, from_agent TEXT NOT NULL, to_agent TEXT NOT NULL,
    subject TEXT, body TEXT, priority TEXT NOT NULL DEFAULT 'medium',
    source TEXT DEFAULT 'system', status TEXT NOT NULL DEFAULT 'pending',
    retry_count INTEGER NOT NULL DEFAULT 0, max_retries INTEGER NOT NULL DEFAULT 5,
    metadata TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')),
    attempted_at TEXT, delivered_at TEXT, acknowledged_at TEXT, archived_at TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, subject TEXT, participants TEXT, task_id TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


@pytest.fixture
def bus(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    db = data / "state" / "tasks.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(SCHEMA)
    conn.close()
    monkeypatch.setenv("ORCHESTRA_DIR", str(data))
    monkeypatch.setenv("MSG_STORE_NO_KICK", "1")
    monkeypatch.delenv("ORCHESTRA_MSG_DEFAULT_PRIORITY", raising=False)
    ms.MessageStore(db_path=str(db)).migrate()
    return tmp_path, data, db


def _toml(tmp_path, body, name="orchestra.toml"):
    p = tmp_path / name
    p.write_text(body)
    return p


def _send(bus, cfg, *extra, env_priority=None):
    tmp_path, data, db = bus
    env = {k: v for k, v in os.environ.items()
           if k not in ("TMUX", "TMUX_PANE", "ORCHESTRA_MSG_DEFAULT_PRIORITY", "ORCHESTRA_TENANT")}
    env.update(ORCHESTRA_DIR=str(data), MSG_DB_PATH=str(db), MSG_STORE_NO_KICK="1", ORCHESTRA_CONFIG=str(cfg))
    if env_priority is not None:
        env["ORCHESTRA_MSG_DEFAULT_PRIORITY"] = env_priority
    r = subprocess.run([sys.executable, str(ROOT / "msg_store.py"), "send", "--from", "alice", "--to", "bob",
                        "--subject", "s", "--body", "a real body here", *extra],
                       capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    mid = json.loads(r.stdout)["id"]
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute("SELECT priority FROM messages WHERE id=?", (mid,)).fetchone()[0]
    finally:
        conn.close()


# ── the setting ───────────────────────────────────────────────────────────────

def test_default_is_medium_without_config_or_env(monkeypatch):
    monkeypatch.delenv("ORCHESTRA_MSG_DEFAULT_PRIORITY", raising=False)
    assert S.message_default_priority_from(None) == "medium"
    assert S.message_default_priority_from({}) == "medium"
    assert S.message_default_priority_from({"messages": {"tenant": "x"}}) == "medium"


def test_config_sets_it_and_env_overrides_it(monkeypatch):
    monkeypatch.delenv("ORCHESTRA_MSG_DEFAULT_PRIORITY", raising=False)
    raw = {"messages": {"default_priority": "High"}}
    assert S.message_default_priority_from(raw) == "high"
    monkeypatch.setenv("ORCHESTRA_MSG_DEFAULT_PRIORITY", "low")
    assert S.message_default_priority_from(raw) == "low"


def test_a_value_that_is_not_a_priority_is_ignored(monkeypatch):
    monkeypatch.setenv("ORCHESTRA_MSG_DEFAULT_PRIORITY", "normal")          # not a tier: config decides
    assert S.message_default_priority_from({"messages": {"default_priority": "high"}}) == "high"
    monkeypatch.delenv("ORCHESTRA_MSG_DEFAULT_PRIORITY")
    for bad in ("normal", "urgent", "", 3, None, ["high"]):
        assert S.message_default_priority_from({"messages": {"default_priority": bad}}) == "medium", bad


def test_an_unreadable_config_is_medium(tmp_path, monkeypatch):
    monkeypatch.delenv("ORCHESTRA_MSG_DEFAULT_PRIORITY", raising=False)
    bad = _toml(tmp_path, "[messages\ndefault_priority = 'high'\n")
    assert S.message_default_priority(config_path=bad) == "medium"
    assert S.message_default_priority(config_path=tmp_path / "missing.toml") == "medium"
    good = _toml(tmp_path, '[messages]\ndefault_priority = "high"\n', "good.toml")
    assert S.message_default_priority(config_path=good) == "high"


def test_the_example_config_documents_medium():
    raw = S.read_toml(ROOT / "orchestra.example.toml")
    assert raw["messages"]["default_priority"] == "medium"


# ── by effect: the stored row from a real `msg_store.py send` ──────────────────

def test_cli_unflagged_send_is_medium_on_an_install_without_the_key(bus):
    tmp_path = bus[0]
    assert _send(bus, _toml(tmp_path, '[messages]\ntenant = ""\n')) == "medium"
    assert _send(bus, tmp_path / "missing.toml") == "medium"


def test_cli_unflagged_send_takes_the_configured_default(bus):
    cfg = _toml(bus[0], '[messages]\ndefault_priority = "high"\n')
    assert _send(bus, cfg) == "high"


def test_cli_explicit_priority_always_wins(bus):
    cfg = _toml(bus[0], '[messages]\ndefault_priority = "high"\n')
    assert _send(bus, cfg, "--priority", "low") == "low"
    assert _send(bus, cfg, "--priority", "medium") == "medium"
    assert _send(bus, cfg, "--priority", "normal") == "normal"   # unchanged: the CLI never refused a value


def test_cli_env_overrides_the_config(bus):
    cfg = _toml(bus[0], '[messages]\ndefault_priority = "high"\n')
    assert _send(bus, cfg, env_priority="low") == "low"
    assert _send(bus, cfg, env_priority="bogus") == "high"


def test_the_python_api_default_is_unchanged(bus, monkeypatch):
    """Only the CLI reads the setting: MessageStore.send() callers keep their own default."""
    tmp_path, data, db = bus
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_toml(tmp_path, '[messages]\ndefault_priority = "high"\n')))
    mid = ms.MessageStore(db_path=str(db)).send(from_agent="alice", to_agent="bob", type="message",
                                                subject="s", body="a real body here")
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("SELECT priority FROM messages WHERE id=?", (mid,)).fetchone()[0] == "medium"
    finally:
        conn.close()
