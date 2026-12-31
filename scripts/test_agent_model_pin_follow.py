"""A person's model switch moves the seat's pin (state/model_pins.json) with it (gm msg_640e79d6, 12-31).

An install that pins seats has its spawn paths launch a pinned seat on its pin whatever the stored model says.
A person switched a pinned seat from the phone; the pin was never touched, and the next green spawned on the
old pinned model. The gateway now sets the pin to the person's pick, in place (one inode: the file is shared by
more than one path). limit-watch's automatic drop leaves the pin alone.
"""
import json
import os

import scripts.watch_gateway as G
from scripts.test_agent_model import _Req, _body, gw  # noqa: F401  (fixture)
from scripts.test_agent_model_deferred import SID, SONNET, seat  # noqa: F401  (fixture)
import scripts.agent_model_pending as AMP
from scripts.test_gateway_scopes import _run

OLD, NEW = "claude-opus-5-5", "claude-sonnet-5-5"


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
    assert _put(model=OLD).status == 200
    assert not p.exists()


def test_a_green_alias_moves_its_roots_pin(gw, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"dev": OLD})
    assert G._follow_model_pin("dev-g7", NEW) is True
    assert json.loads(p.read_text()) == {"dev": NEW}
    assert G._follow_model_pin("dev-g7", NEW) is False      # already there: nothing written


def test_limit_watchs_drop_leaves_the_pin(gw, tmp_path):
    p = _pins(tmp_path / "model_pins.json", {"dev": OLD})
    status, body = G._put_model("dev", NEW, [{"id": OLD, "title": "Opus 5.5"}, {"id": NEW, "title": "Sonnet 5.5"}],
                                "limit-watch", person=False)
    assert status == 200 and body["stored"] is True
    assert json.loads(p.read_text()) == {"dev": OLD}


def test_an_unreadable_pin_file_says_the_seat_did_not_keep_it(gw, tmp_path):
    p = tmp_path / "model_pins.json"
    p.write_text("{not json")
    r = _put()
    b = _body(r)
    assert r.status == 200 and b["switching"] == "switched" and b["stored"] is False and "warning" in b
    assert p.read_text() == "{not json"     # never rewritten from a bad read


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
