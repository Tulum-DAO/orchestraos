"""Fences for the Jev suite: fully offline, nothing written outside tmp_path.

  * scripts/ goes on sys.path so `import jev` resolves to THIS tree's package (asserted).
  * The provider alarm never sends (alarm._send stubbed), never files or retires a card (alarm._spawn_sync
    stubbed) and remembers its last alarm and any outage in tmp.
  * Every Jev env var is cleared; JEV_DOTENV points at a missing file so the real
    ~/.orchestra/.env key can never be read; JEV_STATE_DIR / JEV_LOG go to tmp.
  * Outbound sockets are refused except to loopback (the fake provider server).
"""
import os
import socket
import sys

import pytest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

JEV_ENV = ("JEV_BACKEND", "JEV_LIVE", "TYPESAFE_API_KEY", "OPENROUTER_API_KEY", "JEV_DOTENV", "JEV_LOG",
           "JEV_STATE_DIR", "JEV_GUARD_GATES", "JEV_WRITE_ROOTS", "JEV_GUARD_FAIL", "JEV_COMPACT_LINES",
           "JEV_CONTEXT_WINDOW", "JEV_KEEP_RECENT_TOKENS", "JEV_HOOKS_DISABLED", "JEV_HOOK_ALLOW_MOCK",
           "JEV_HOOK_TIMEOUT_MS", "JEV_GUARD_FAIL_HEADLESS", "JEV_ALARM_TO", "JEV_ALARM_STATE", "JEV_FLEET_PROMPT_DIRS", "JEV_CARD_FROM", "JEV_OPERATOR_NAME")


@pytest.fixture(autouse=True)
def jev_fence(monkeypatch, tmp_path):
    for k in JEV_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")    # an interactive seat unless a test says headless
    monkeypatch.setenv("JEV_DOTENV", str(tmp_path / "no-such.env"))
    monkeypatch.setenv("JEV_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("JEV_LOG", str(tmp_path / "jev.jsonl"))
    monkeypatch.setenv("JEV_ALARM_STATE", str(tmp_path / "provider-alarm.json"))
    from jev import alarm
    monkeypatch.setattr(alarm, "_send", lambda to, subject, body: True)   # a test never mails anyone
    monkeypatch.setattr(alarm, "_spawn_sync", lambda: True)               # ...and never files a card

    real_connect = socket.socket.connect

    def loopback_only(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise OSError(f"jev test fence: outbound connection to {host!r} refused")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    from jev import client
    client.reset_shared()
    yield
    client.reset_shared()
