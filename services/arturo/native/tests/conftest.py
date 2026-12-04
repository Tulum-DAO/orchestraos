"""Every native test: the live service's opt-ins are off unless a test sets them (run.sh sets them for the service;
a shell that sourced it must never make a test run a real brain, mail the fleet or text the owner)."""
import pytest


@pytest.fixture(autouse=True)
def _no_live_opt_ins(monkeypatch):
    for k in ("ARTURO_NATIVE_AFTER_CALL_ANSWER", "ARTURO_MISS_MAIL_TO"):
        monkeypatch.delenv(k, raising=False)
