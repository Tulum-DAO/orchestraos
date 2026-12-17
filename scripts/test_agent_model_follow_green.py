"""A switch on the blue is queued for its live green pane too (gm msg_0900e7c2, 12-17).

intentmagic-health-page: a green prewarmed before the switch kept the old model in its pane; promoted as it
was, the seat came back on it. The gateway queues the blue's pick for each live green ('<root>-g<N>'), and the
deferred pass applies it the moment the green is idle, through the same confirmed path.
"""
import pytest

import scripts.agent_model as AM
import scripts.agent_model_pending as AMP
import scripts.watch_gateway as G
from scripts.test_agent_model import _Req, _body, gw  # noqa: F401  (fixture)
from scripts.test_gateway_scopes import _run

OLD, NEW = "claude-opus-5-5", "claude-sonnet-5-5"
SIDS = {"dev": ["sid-blue"], "dev-g2": ["sid-green"]}


class _Det:
    def __init__(self):
        self.state = {"dev": "idle", "dev-g2": "idle"}

    def get_agent_status(self, s):
        return {"state": self.state.get(s, "idle")}


@pytest.fixture
def fleet(gw, monkeypatch, tmp_path):
    """The gw fixture's blue 'dev' plus a prewarmed green 'dev-g2' on the old model."""
    monkeypatch.setenv("AGENT_MODEL_PENDING_FILE", str(tmp_path / "pending.json"))
    cur = {"dev": OLD, "dev-g2": OLD}
    live = {"dev", "dev-g2"}
    monkeypatch.setattr(G, "_tmux_session_names", lambda: set(live))
    monkeypatch.setattr(G, "_seat_for_session", lambda s: (s, {}, "claude", cur[s]) if s in cur else (None, None, None, None))
    monkeypatch.setattr(G, "_seat_session_ids", lambda s, meta=None: list(SIDS.get(s, [])))
    det = _Det()
    monkeypatch.setattr(G, "_agent_status", lambda: det)
    import identity_store.identity_writer as IW
    monkeypatch.setattr(IW, "green_alias_sessions", lambda d, root: ["dev-g2"] if root == "dev" else [])
    typed = []
    monkeypatch.setattr(AM, "switch_live", lambda **kw: (typed.append((kw["find_jsonl"], kw["model"])) or
                                                         (200, {"ok": True, "model": kw["model"], "switching": "switched"})))
    return {"cur": cur, "live": live, "det": det, "typed": typed, "stored": gw["stored"]}


def _put(session="dev", model=NEW):
    return _run(G.handle_agent_model(_Req("PUT", {"session": session, "model": model}, actor="app:ios")))


def _pending(session):
    return AMP.get(AMP.state_path(G.ORCH_DIR), session)


def test_a_blue_switch_queues_the_same_pick_for_its_live_green(fleet):
    r = _put()
    assert r.status == 200 and _body(r)["greens_following"] == ["dev-g2"]
    e = _pending("dev-g2")
    assert e["model"] == NEW and e["sids"] == ["sid-green"] and e["by"].endswith(":follow-blue")
    assert ("dev", {"model": NEW}) in fleet["stored"]


def test_the_deferred_pass_switches_the_green_and_stores_it_through_its_alias(fleet):
    _put()
    out = dict(G._apply_pending_model_switches())
    assert out.get("dev-g2") == "switched"
    assert [m for _, m in fleet["typed"]] == [NEW, NEW]          # the blue at once, then the green
    assert ("dev-g2", {"model": NEW}) in fleet["stored"]          # shims.model_peers maps it to the real slot
    assert _pending("dev-g2") is None


def test_a_green_already_on_the_model_is_not_queued(fleet):
    fleet["cur"]["dev-g2"] = NEW
    assert "greens_following" not in _body(_put())
    assert _pending("dev-g2") is None


def test_a_green_pane_that_is_gone_is_not_queued(fleet):
    fleet["live"].discard("dev-g2")
    assert "greens_following" not in _body(_put())
    assert _pending("dev-g2") is None


def test_a_green_whose_identity_cannot_be_read_is_never_queued_blind(fleet, monkeypatch):
    monkeypatch.setattr(G, "_seat_session_ids", lambda s, meta=None: [] if s == "dev-g2" else SIDS[s])
    assert "greens_following" not in _body(_put())
    assert _pending("dev-g2") is None


def test_a_switch_that_was_not_stored_queues_nothing(fleet, monkeypatch):
    import identity_store.identity_writer as IW
    monkeypatch.setattr(IW, "update_session", lambda d, root, f: False)
    _put()
    assert _pending("dev-g2") is None


def test_a_green_switch_itself_follows_nothing(fleet):
    """A pick on the green pane is the green's own: no further greens, the blue untouched."""
    r = _put("dev-g2")
    assert r.status == 200 and "greens_following" not in _body(r)
    assert _pending("dev") is None


def test_switching_the_blue_back_drops_the_greens_stale_pick(fleet):
    """A->B queues B for a busy green; back to A before it ran: B must never be typed (review on #946)."""
    fleet["det"].state["dev-g2"] = "working"
    _put(model=NEW)
    assert _pending("dev-g2")["model"] == NEW
    fleet["cur"]["dev"] = NEW
    _put(model=OLD)
    assert _pending("dev-g2") is None
    fleet["det"].state["dev-g2"] = "idle"
    G._apply_pending_model_switches()
    assert [m for _, m in fleet["typed"]] == [NEW, OLD]       # the blue twice, the green never


def test_a_pick_waiting_on_a_green_that_was_promoted_follows_it_to_the_root(fleet):
    """The promote renames '<root>-g<N>' to <root>: the same agent (same sids) gets the pick."""
    fleet["det"].state["dev-g2"] = "working"
    _put()
    fleet["live"].discard("dev-g2")                           # promoted: the pane now answers as 'dev'
    fleet["cur"]["dev"] = OLD
    SIDS_BEFORE = dict(SIDS)
    SIDS["dev"] = ["sid-green"]
    try:
        out = dict(G._apply_pending_model_switches())
        assert out.get("dev-g2") == "carried to dev"
        assert _pending("dev")["model"] == NEW and _pending("dev-g2") is None
        out = dict(G._apply_pending_model_switches())
        assert out.get("dev") == "switched"
    finally:
        SIDS.clear(); SIDS.update(SIDS_BEFORE)


def test_a_vanished_green_whose_root_is_another_agent_is_closed(fleet):
    fleet["det"].state["dev-g2"] = "working"
    _put()
    fleet["live"].discard("dev-g2")                           # gone; 'dev' still the old blue (other sids)
    assert dict(G._apply_pending_model_switches()).get("dev-g2", "").startswith("failed")


def test_a_carry_waits_while_the_promoted_seat_is_being_switched(fleet, monkeypatch):
    """Review r2: a person's switch on the promoted seat holds its lock; the carry leaves the pick waiting."""
    fleet["det"].state["dev-g2"] = "working"
    _put()
    fleet["live"].discard("dev-g2")
    SIDS["dev"], before = ["sid-green"], SIDS["dev"]
    try:
        with G._model_switch_lock("dev", 1.0):
            import threading
            out = {}
            t = threading.Thread(target=lambda: out.update(dict(G._apply_pending_model_switches())))
            t.start(); t.join(20)
        assert "dev-g2" not in out and _pending("dev-g2") is not None and _pending("dev") is None
    finally:
        SIDS["dev"] = before
