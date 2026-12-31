"""A person's model switch moves the seat's pin (state/model_pins.json) with it (gm msg_640e79d6, 12-31).

An install that pins seats has its spawn paths launch a pinned seat on its pin whatever the stored model says.
A person switched a pinned seat from the phone; the pin was never touched, and the next green spawned on the
old pinned model. The gateway now sets the pin to the person's pick, in place (one inode: the file is shared by
more than one path). limit-watch's automatic drop leaves the pin alone.
"""
import json
import os

import pytest

import scripts.watch_gateway as G
from scripts.test_agent_model import _Req, _body, gw  # noqa: F401  (fixture)
from scripts.test_agent_model_deferred import SID, SONNET, seat  # noqa: F401  (fixture)
from scripts.test_agent_model import FABLE, OPUS1M, _drop, fable  # noqa: F401  (fixture)
import scripts.agent_model as AM
import scripts.agent_model_pending as AMP
from scripts.test_gateway_scopes import _run

OLD, NEW = "claude-opus-5-5", "claude-sonnet-5-5"


@pytest.fixture(autouse=True)
def _own_pending_file(monkeypatch, tmp_path):
    """Each test its own record of waiting and last switches (the re-pick repair reads the last one)."""
    monkeypatch.setenv("AGENT_MODEL_PENDING_FILE", str(tmp_path / "pending.json"))


def _pins(path, data):
    path.write_text(json.dumps(data))
    return path


def _put(model=NEW, actor="app:ios", session="dev"):
    return _run(G.handle_agent_model(_Req("PUT", {"session": session, "model": model}, actor=actor)))


def test_a_person_switch_moves_the_seats_pin_in_place(gw, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"dev": OLD, "other": OLD})
    ino = os.stat(p).st_ino
    r = _put()
    assert r.status == 200 and _body(r)["stored"] is True
    assert json.loads(p.read_text()) == {"dev": NEW, "other": OLD}
    assert os.stat(p).st_ino == ino          # edited in place, never replaced


def test_a_seat_without_a_pin_gets_none_and_no_file_is_made(gw, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"other": OLD})
    assert _put().status == 200
    assert json.loads(p.read_text()) == {"other": OLD}
    p.unlink()
    r = _put()                                   # a real switch (NEW is not the seat's model), with no pin file
    assert r.status == 200 and _body(r)["stored"] is True and "pin_warning" not in _body(r)
    assert not p.exists()


def test_a_green_alias_moves_its_roots_pin(gw, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"dev": OLD})
    assert G._follow_model_pin("dev-g7", NEW) is True
    assert json.loads(p.read_text()) == {"dev": NEW}
    assert G._follow_model_pin("dev-g7", NEW) is False      # already there: nothing written


def test_limit_watchs_drop_through_the_handler_leaves_the_pin(gw, fable, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"dev": FABLE})
    r = _drop()                                  # X-Actor automation:limit-watch, Fable -> Opus 5.5 [1m]
    assert r.status == 200 and _body(r)["stored"] is True and gw["live"] == [OPUS1M]
    assert json.loads(p.read_text()) == {"dev": FABLE}


def test_an_unreadable_pin_file_is_no_pin_and_is_never_rewritten(gw, tmp_path):
    # the pin reader applies no pins from it, so the stored model is what the next spawn uses: the switch was kept
    p = tmp_path / "model_pins.json"
    p.write_text("{not json")
    r = _put()
    b = _body(r)
    assert r.status == 200 and b["stored"] is True and "pin_warning" not in b and "warning" not in b
    assert p.read_text() == "{not json"


def test_a_pin_that_cannot_be_written_is_a_warning_never_a_false_not_stored(gw, tmp_path, monkeypatch):
    _pins(tmp_path / "model_pins.json", {"dev": OLD})
    monkeypatch.setattr(G.os, "pwrite", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    r = _put()
    b = _body(r)
    assert r.status == 200 and b["stored"] is True and "pin_warning" in b and "warning" not in b


def test_a_next_rotation_switch_moves_the_pin_and_a_failed_pin_is_no_502(gw, tmp_path, monkeypatch):
    monkeypatch.setattr(G, "_seat_for_session", lambda s: ("dev", {}, "gemini", "gemini-a"))
    monkeypatch.setattr(AM, "load_catalog", lambda rt, pp, st: [{"id": "gemini-a", "title": "A"},
                                                               {"id": "gemini-b", "title": "B"}])
    p = _pins(tmp_path / "model_pins.json", {"dev": "gemini-a"})
    r = _put(model="gemini-b")
    assert r.status == 200 and _body(r)["switching"] == "next_rotation" and _body(r)["stored"] is True
    assert json.loads(p.read_text()) == {"dev": "gemini-b"}
    _pins(p, {"dev": "gemini-a"})
    monkeypatch.setattr(G.os, "pwrite", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(G, "_seat_for_session", lambda s: ("dev", {}, "gemini", "gemini-a"))
    r = _put(model="gemini-b")
    assert r.status == 200 and _body(r)["stored"] is True and "pin_warning" in _body(r)


def test_re_picking_the_model_it_is_on_repairs_a_stale_pin(gw, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"dev": NEW})       # the seat runs OLD; a stale pin says NEW
    r = _put(model=OLD)
    assert r.status == 200 and _body(r)["changed"] is False
    assert json.loads(p.read_text()) == {"dev": OLD}


def test_a_shorter_pin_is_padded_in_place_so_a_reader_never_sees_a_mix(gw, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"dev": "claude-a-much-longer-model-name[1m]", "x": "y"})
    ino, size = os.stat(p).st_ino, os.path.getsize(p)
    assert G._follow_model_pin("dev", "c") is True
    assert os.stat(p).st_ino == ino and os.path.getsize(p) == size     # never truncated: padded to the old length
    assert json.loads(p.read_text()) == {"dev": "c", "x": "y"}


def test_a_busy_seats_deferred_switch_moves_the_pin_when_it_applies(seat, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"dev": OLD})
    assert _put(SONNET).status == 202
    assert json.loads(p.read_text()) == {"dev": OLD}          # nothing switched yet, the pin waits too
    seat["det"].state = "idle"
    assert G._apply_pending_model_switches() == [("dev", "switched")]
    assert json.loads(p.read_text()) == {"dev": SONNET}


def test_a_deferred_switch_limit_watch_queued_leaves_the_pin(seat, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"dev": OLD})
    AMP.put(AMP.state_path(G.ORCH_DIR), "dev", SONNET, current=OLD, sids=[SID], by="limit-watch")
    seat["det"].state = "idle"
    assert G._apply_pending_model_switches() == [("dev", "switched")]
    assert seat["stored"] == [("dev", {"model": SONNET})]
    assert json.loads(p.read_text()) == {"dev": OLD}
    assert G._by_limit_watch("limit-watch:follow-blue") and not G._by_limit_watch("ios:follow-blue")


def test_a_green_follow_echo_never_moves_the_pin(seat, tmp_path):
    # the blue's switch already moved the pin (keyed by root); a follow applied later must not write an older pick back
    p = _pins(tmp_path / "model_pins.json", {"dev": "claude-haiku-4-5-20251001"})
    AMP.put(AMP.state_path(G.ORCH_DIR), "dev", SONNET, current=OLD, sids=[SID], by="ios:follow-blue")
    seat["det"].state = "idle"
    assert G._apply_pending_model_switches() == [("dev", "switched")]
    assert json.loads(p.read_text()) == {"dev": "claude-haiku-4-5-20251001"}


def test_re_picking_to_cancel_a_waiting_switch_leaves_the_pin(seat, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"dev": SONNET})       # the seat runs OLD (busy); the pin says SONNET
    assert _put(SONNET).status == 202                              # queued, pin already SONNET
    r = _put(OLD)                                                  # the model it is on: cancels the waiting pick
    assert r.status == 200 and _body(r).get("cancelled") is True
    assert json.loads(p.read_text()) == {"dev": SONNET}


def test_re_picking_while_on_limit_watchs_drop_leaves_the_pin(gw, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"dev": NEW})
    AMP.note_switched(AMP.state_path(G.ORCH_DIR), "dev", OLD, "limit-watch")
    r = _put(model=OLD)
    assert r.status == 200 and _body(r)["changed"] is False
    assert json.loads(p.read_text()) == {"dev": NEW}


def test_a_file_the_gateway_cannot_write_warns_only_for_a_seat_with_a_pin(gw, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"other": OLD})
    os.chmod(p, 0o444)
    try:
        if os.access(p, os.W_OK):
            pytest.skip("running as root: the mode does not stop a write")
        r = _put()
        assert r.status == 200 and _body(r)["stored"] is True and "pin_warning" not in _body(r)   # no pin for dev
        os.chmod(p, 0o644)
        _pins(p, {"dev": OLD})
        os.chmod(p, 0o444)
        r = _put()
        assert r.status == 200 and _body(r)["stored"] is True and "pin_warning" in _body(r)
    finally:
        os.chmod(p, 0o644)


def test_a_short_write_is_a_warning_that_says_so(gw, tmp_path, monkeypatch, caplog):
    _pins(tmp_path / "model_pins.json", {"dev": OLD})
    real = os.pwrite
    monkeypatch.setattr(G.os, "pwrite", lambda fd, data, off: real(fd, data[:5], off))
    b = _body(_put())
    assert b["stored"] is True and "pin_warning" in b
    assert "short write" in caplog.text

