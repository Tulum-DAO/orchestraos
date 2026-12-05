"""The gateway's own /model switch answers the confirm dialog it opens, so that dialog is not a question for a person.

On a seat with history, `/model <id>` asks "Switch model? 1. Yes / 2. No" and switch_live answers it (scripts/
agent_model.py). While it did, the detector read the seat as waiting_permission with a menu: the dashboard said
"needs you" and drew an "On screen" card (seen 2026-12-05). The switch now writes
state/model-switching/<session>.json right before it types, and the detector reads that dialog as working
("Switching model") with no menu. A person's own /model (no marker), or a marker left by a crashed switch
(older than SWITCHING_MARKER_MAX_S), still reads waiting.
The marker names the model asked for and covers only an open switch dialog offering THAT model: a person's question
shown during the switch window, or a dialog for another model, still reads as needing you.
The fixture is that dialog, captured on a scratch seat (Claude Code 2.1.284).
"""
import importlib.util
import json
import os
import sys
import time

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
from scripts import agent_model as AM  # noqa: E402

SESSION = "switch-marker-test-seat"


@pytest.fixture(scope="module")
def A():
    spec = importlib.util.spec_from_file_location("agent_status_switch_ut", os.path.join(_HERE, "agent-status.py"))
    m = importlib.util.module_from_spec(spec)
    argv, sys.argv = sys.argv, ["agent-status.py"]
    try:
        spec.loader.exec_module(m)
    finally:
        sys.argv = argv
    return m


# The model the fixture's dialog offers ("Opus 5.5 (1M context)").
DIALOG_MODEL = "claude-opus-5-5[1m]"


def _dialog():
    with open(os.path.join(_HERE, "fixtures", "model-switch", "dialog_open.v2.1.284.ansi"), encoding="utf-8") as f:
        return f.read()


def _persons_question():
    with open(os.path.join(_HERE, "fixtures", "claude-2.1.284", "auq_multi_select.pane.txt"), encoding="utf-8") as f:
        return f.read()


def _wire(A, monkeypatch, tmp_path, marker_age=None, model=DIALOG_MODEL, screen=_dialog, marker=None):
    orch = tmp_path / "orch"
    (orch / "state").mkdir(parents=True)
    monkeypatch.setattr(A, "ORCH_DIR", str(orch))
    monkeypatch.setattr(A, "check_claude_process",
                        lambda s: {"running": True, "cpu": 0.5, "pid": 1234, "rss_mb": 100, "elapsed": "01:00"})
    monkeypatch.setattr(A, "get_tmux_output", lambda s, *a, **k: screen())
    monkeypatch.setattr(A, "EVENTS_DIR", str(tmp_path))
    monkeypatch.setattr(A, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(A, "get_pane_id", lambda s: "%9")
    monkeypatch.setattr(A, "_read_deriver_snapshot", lambda: None)
    with open(tmp_path / "9.json", "w") as f:     # the seat's last hook: its turn ended (no hook fires for /model)
        json.dump({"event": "Stop", "state": "idle", "ts": time.time() - 30, "tool": ""}, f)
    if marker_age is not None:
        AM.write_switching_marker(orch, SESSION, model=model, now=lambda: time.time() - marker_age)
    if marker is not None:      # a marker file written by hand (an older shape)
        p = AM.switching_marker_path(orch, SESSION)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(marker))
    return A.get_agent_status(SESSION)


def _menu(st):
    return st.get("pending_menu") or (st.get("screen") or {}).get("pending_menu")


def test_the_fixture_is_the_open_switch_dialog(A):
    st = A.parse_status(_dialog(), runtime="claude")
    assert st["state"] == "waiting_permission" and st.get("pending_menu")
    assert AM.switch_dialog(A.strip_ansi(_dialog())) is not None


def test_the_gateways_own_switch_reads_switching_not_needs_you(A, monkeypatch, tmp_path):
    st = _wire(A, monkeypatch, tmp_path, marker_age=1.0)
    assert st["state"] == "working", st
    assert st["activity"] == "Switching model"
    assert not _menu(st), "no bridge card and no On-screen prompt for the switch's own dialog"


def test_a_persons_own_model_switch_still_reads_waiting(A, monkeypatch, tmp_path):
    st = _wire(A, monkeypatch, tmp_path, marker_age=None)
    assert st["state"] == "waiting_permission", st
    assert _menu(st)


def test_a_marker_left_by_a_crashed_switch_hides_nothing(A, monkeypatch, tmp_path):
    st = _wire(A, monkeypatch, tmp_path, marker_age=AM.SWITCHING_MARKER_MAX_S + 5)
    assert st["state"] == "waiting_permission", st


def test_a_persons_question_during_the_switch_window_still_reads_needs_you(A, monkeypatch, tmp_path):
    # The marker is fresh, but the screen is not the switch's dialog: a question that came up while the switch ran.
    st = _wire(A, monkeypatch, tmp_path, marker_age=1.0, screen=_persons_question)
    assert st["state"] == "waiting_permission", st
    assert _menu(st), "the person's question keeps its card"


def test_a_dialog_for_another_model_still_reads_needs_you(A, monkeypatch, tmp_path):
    # The gateway asked for Sonnet; the dialog on screen offers Opus. The switch declines it ("2"); it is not covered.
    st = _wire(A, monkeypatch, tmp_path, marker_age=1.0, model="claude-sonnet-5-5")
    assert st["state"] == "waiting_permission", st
    assert _menu(st)


@pytest.mark.parametrize("marker", [{"ts": None}, {"ts": "now"}, {"pid": 1}, [1, 2]],
                         ids=["ts-null", "ts-text", "no-ts", "not-a-dict"])
def test_a_malformed_marker_hides_nothing(A, monkeypatch, tmp_path, marker):
    st = _wire(A, monkeypatch, tmp_path, marker=marker)
    assert st["state"] == "waiting_permission", st


def test_a_marker_that_names_no_model_hides_nothing(A, monkeypatch, tmp_path):
    # The first shape of the marker (ts + pid only) covered any dialog; it now covers none.
    st = _wire(A, monkeypatch, tmp_path, marker={"ts": time.time(), "pid": 1})
    assert st["state"] == "waiting_permission", st
    assert _menu(st)


def test_only_an_open_dialog_is_covered(A):
    marker = {"ts": time.time(), "model": DIALOG_MODEL}
    assert AM.is_marked_switch_dialog(marker, A.strip_ansi(_dialog()))
    # The same dialog with a prompt under it is scrollback, not open.
    assert not AM.is_marked_switch_dialog(marker, A.strip_ansi(_dialog()) + "\n❯ \n")
    assert not AM.is_marked_switch_dialog({**marker, "model": "claude-opus-5"}, A.strip_ansi(_dialog())), \
        "Opus 5 is not Opus 5.5"


def test_the_detector_and_the_switch_agree_on_the_marker(A, tmp_path):
    assert A.SWITCHING_MARKER_MAX_S == AM.SWITCHING_MARKER_MAX_S
    p = AM.write_switching_marker(tmp_path, SESSION, model=DIALOG_MODEL, title="Opus 5.5")
    assert p == tmp_path / "state" / "model-switching" / f"{SESSION}.json"
    m = json.loads(p.read_text())
    assert (m["model"], m["title"]) == (DIALOG_MODEL, "Opus 5.5")
    AM.clear_switching_marker(tmp_path, SESSION)
    AM.clear_switching_marker(tmp_path, SESSION)      # twice: already gone is fine
    assert not p.exists()


def _switch(tmp_path, screen, events):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"model": "claude-sonnet-5-5"}))
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text("")

    def send(text):
        events.append(("send", text))
        with open(jsonl, "a") as f:
            f.write(json.dumps({"type": "user", "timestamp": "2099-01-01T00:00:00Z", "message": {
                "content": "<local-command-stdout>Set model to Opus 5.5 and saved as your default"
                           "</local-command-stdout>"}}) + "\n")
        return True, {}

    return AM.switch_live(model="claude-opus-5-5", settings_path=settings, send=send, find_jsonl=lambda: jsonl,
                          capture=lambda: screen, keys=lambda k: events.append(("key", k)),
                          on_typing=lambda: events.append(("mark",)), sleep=lambda s: None, timeout_s=0.1,
                          settle_s=0, recheck_s=0)


def test_switch_live_marks_right_before_it_types(tmp_path):
    events = []
    _switch(tmp_path, "❯ \n", events)
    assert events[:2] == [("mark",), ("send", "/model claude-opus-5-5")]


def test_switch_live_never_marks_over_a_question_that_is_not_its_own(A, tmp_path):
    events = []
    status, _ = _switch(tmp_path, A.strip_ansi(_dialog()), events)
    assert status == 409
    assert events == [], "a person's dialog already up: nothing typed, nothing marked"


# ---- the gateway's PUT /agent-model writes the marker through switch_live and always clears it ----------------

def test_the_gateway_marks_its_own_switch_and_clears_the_marker_after(monkeypatch, tmp_path):
    import scripts.watch_gateway as G

    monkeypatch.setenv("AGENT_MODEL_PENDING_FILE", str(tmp_path / "pending.json"))
    monkeypatch.setenv("AGENT_EFFORT_FILE", str(tmp_path / "efforts.json"))
    monkeypatch.setattr(G, "ORCH_DIR", tmp_path)
    monkeypatch.setattr(G, "gateway_token", lambda: "fleet-token-value")
    monkeypatch.setattr(G, "_tmux_session_names", lambda: {"dev"})
    monkeypatch.setattr(G, "_seat_for_session", lambda s: ("dev", {}, "claude", "claude-opus-5-5"))
    monkeypatch.setattr(G, "_headless_seat_for", lambda s: None)
    marker = AM.switching_marker_path(tmp_path, "dev")
    seen = []

    def fake_switch(**kw):
        kw["on_typing"]()
        seen.append(marker.exists())
        seen.append(json.loads(marker.read_text())["model"])
        raise RuntimeError("the switch died mid-way")

    monkeypatch.setattr(AM, "switch_live", fake_switch)
    try:
        G._switch_model_now("dev", "claude-sonnet-5-5", "dev", {}, "claude", "claude-opus-5-5",
                            [{"id": "claude-sonnet-5-5", "title": "Sonnet 5.5"}], {"how": "live"}, "test")
    except Exception:  # noqa: BLE001 — whatever the gateway does with the error, the marker must be gone
        pass
    assert seen == [True, "claude-sonnet-5-5"], "the marker is up while the switch types, naming the model asked for"
    assert not marker.exists(), "and gone when it ends, even when it fails"
