"""A headless seat resumes its CANONICAL session, never a cached one (switch-follows-swap A, gm msg_016ea1a6).

07:19 12-31: a takeover made the supervisor resume the sid in state/headless/<seat>/seat.json, which belonged to a
generation retired two swaps earlier; the operator's message went to it. The identity store's canonical pointer is
the one source: canonical -> generations.session_id.
"""
import json
import os
import sqlite3
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import headless_switch as HS  # noqa: E402
import seat_supervisor as SS  # noqa: E402


def _store(tmp_path, rows):
    (tmp_path / "state").mkdir(exist_ok=True)
    c = sqlite3.connect(tmp_path / "state" / "orchestra-registry.db")
    c.executescript("CREATE TABLE generations (id INTEGER PRIMARY KEY, root TEXT, generation INT, session_id TEXT);"
                    "CREATE TABLE canonical (root TEXT PRIMARY KEY, generation_id INT, tmux_session TEXT, status TEXT);")
    for i, (root, gen, sid, canonical) in enumerate(rows, 1):
        c.execute("INSERT INTO generations VALUES (?,?,?,?)", (i, root, gen, sid))
        if canonical:
            c.execute("INSERT INTO canonical VALUES (?,?,?,?)", (root, i, root, "online"))
    c.commit()
    c.close()


def test_canonical_sid_reads_the_canonical_generation_only(tmp_path):
    _store(tmp_path, [("seat", 58, "old", False), ("seat", 61, "new", True), ("seat-g62", 1, "green", True)])
    assert HS.canonical_sid("seat", orch_dir=tmp_path) == "new"
    assert HS.canonical_sid("nobody", orch_dir=tmp_path) is None
    assert HS.canonical_sid("seat", orch_dir=tmp_path / "missing") is None


def _transcript(monkeypatch, tmp_path, sid):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    d = tmp_path / "claude" / "projects" / "-repo"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.jsonl").write_text("{}\n")


def _run(monkeypatch, tmp_path, seat_json_sid, session=None):
    """cmd_run up to the Supervisor it builds: the sid it was given."""
    got = {}

    class Sup:
        def __init__(self, seat, **kw):
            got["sid"] = kw["session_id"]
            self.to_tui = False

        async def main(self):
            return 0
    home = tmp_path / "state" / "headless" / "seat"
    home.mkdir(parents=True, exist_ok=True)
    (home / "seat.json").write_text(json.dumps({"seat": "seat", "session_id": seat_json_sid, "cwd": str(tmp_path)}))
    monkeypatch.setattr(SS, "_orch_dir", lambda: tmp_path)
    monkeypatch.setattr(SS.HS, "data_dir", lambda orch_dir=None: tmp_path)
    monkeypatch.setattr(SS, "registry_row", lambda seat, orch: {"runtime": "claude", "cwd": str(tmp_path)})
    monkeypatch.setattr(SS, "Supervisor", Sup)
    monkeypatch.setattr(SS, "pane_id_of", lambda s: "%1")
    monkeypatch.setattr(SS, "settings_file", lambda *a: None)
    a = types.SimpleNamespace(seat="seat", cwd=None, session=session, model=None, claude_bin="claude",
                              no_settings=True, no_message_uuid=True)
    assert SS.cmd_run(a) == 0
    return got["sid"]


def test_the_supervisor_resumes_the_canonical_sid_over_a_stale_seat_json(monkeypatch, tmp_path, capsys):
    _store(tmp_path, [("seat", 58, "retired", False), ("seat", 61, "canon", True)])
    _transcript(monkeypatch, tmp_path, "canon")
    assert _run(monkeypatch, tmp_path, "retired") == "canon"
    assert "not the canonical" in capsys.readouterr().err


def test_a_canonical_sid_with_nothing_to_resume_is_not_taken(monkeypatch, tmp_path, capsys):
    # a promote whose rotation aborted: canonical points at a killed process with no transcript or packet
    _store(tmp_path, [("seat", 61, "dead", True)])
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    assert _run(monkeypatch, tmp_path, "cached") == "cached"
    assert "no transcript or startup packet" in capsys.readouterr().err
    (tmp_path / "state" / "headless" / "seat" / "packet-dead.txt").write_text("ctx")
    assert _run(monkeypatch, tmp_path, "cached") == "dead"      # a promoted session with no turn yet: its packet


def test_an_explicit_session_wins_and_seat_json_is_the_fresh_install_fallback(monkeypatch, tmp_path):
    _store(tmp_path, [("seat", 61, "canon", True)])
    _transcript(monkeypatch, tmp_path, "canon")
    assert _run(monkeypatch, tmp_path, "retired", session="explicit") == "explicit"
    assert _run(monkeypatch, tmp_path / "fresh", "cached") == "cached"


def test_the_takeover_line_carries_the_session_it_was_given():
    assert SS.pane_line("seat", session="abc-123").endswith("run seat --session abc-123")
    assert SS.pane_line("seat").endswith("run seat")


def test_a_rejected_canonical_sid_is_not_taken_back_from_the_registry_row(monkeypatch, tmp_path, capsys):
    # no seat.json, and the registry row (projected from the store) names the same dead canonical sid
    _store(tmp_path, [("seat", 61, "dead", True)])
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(SS, "_orch_dir", lambda: tmp_path)
    monkeypatch.setattr(SS.HS, "data_dir", lambda orch_dir=None: tmp_path)
    monkeypatch.setattr(SS, "registry_row", lambda seat, orch: {"runtime": "claude", "cwd": str(tmp_path),
                                                                "session_id": "dead"})
    monkeypatch.setattr(SS, "Supervisor", lambda *a, **k: (_ for _ in ()).throw(AssertionError("started")))
    a = types.SimpleNamespace(seat="seat", cwd=None, session=None, model=None, claude_bin="claude",
                              no_settings=True, no_message_uuid=True)
    assert SS.cmd_run(a) == 2
    err = capsys.readouterr().err
    assert "not resuming it" in err and "no session id to resume" in err
