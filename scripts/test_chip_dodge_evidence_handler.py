"""#733 gate (orchestraos-builder msg_b0222b2c): POST /agent-message {evidence_file: true} reaches verified_inject, so
endcall's duplicate guard always has its inject file; without the field the call keeps its exact shape."""
import pytest

import scripts.watch_gateway as G
from test_gateway_person_instant import PHONE, _Det, _post, box  # noqa: F401  (fixtures and helpers)


@pytest.fixture(autouse=True)
def _fenced(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "orch"))
    monkeypatch.setattr(G, "ORCH_DIR", tmp_path / "orch")
    monkeypatch.setenv("WATCH_GATEWAY_INJECT_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setenv("PANE_LOCK_DIR", str(tmp_path / "locks"))


@pytest.mark.parametrize("extra,want", [({"evidence_file": True}, True), ({}, None), ({"evidence_file": "yes"}, None)])
def test_evidence_file_reaches_verified_inject(box, monkeypatch, extra, want):
    seen = []
    monkeypatch.setattr(G, "_agent_status", lambda: _Det("idle", "claude"))
    monkeypatch.setattr(G, "verified_inject", lambda *a, **k: (seen.append(k), (True, {"state": "idle", "attempts": 1}))[1])
    _post(box, {**PHONE, "text": "Voice call ended: ok", **extra})
    assert seen and seen[0].get("evidence_file") is want
