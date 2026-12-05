"""DOWN seats: a seat whose agent process exited (pane alive at a shell) is PAGED to its
escalation and the owner channel instead of being held silently; rows stay pending. A blind
detector pages once about itself, never once per seat. Fakes only; nothing is sent."""
import importlib.util
import inspect
import os

import pytest

_here = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("message_router_down",
                                               os.path.join(_here, "message-router.py"))
mr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mr)

OWNER = mr.OWNER_CHANNEL
T = 1_800_000_000.0   # any realistic epoch: page throttles start at 0


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(mr, "log", lambda *a, **k: None)
    monkeypatch.setattr(mr, "_send_page", lambda to, s, b: out.append((to, s, b)))
    monkeypatch.setattr(mr, "escalation_targets", lambda seat: ["lead-a", OWNER])
    return out


def _status(state, running=None):
    st = {"state": state}
    if running is not None:
        st["process"] = {"running": running}
    return st


def test_down_comes_from_the_detector(monkeypatch):
    monkeypatch.setattr(mr, "_detector_status", lambda s: _status("stopped"))
    assert mr.seat_is_down("a") is True
    monkeypatch.setattr(mr, "_detector_status", lambda s: _status("idle", running=False))
    assert mr.seat_is_down("a") is True
    monkeypatch.setattr(mr, "_detector_status", lambda s: _status("working"))
    assert mr.seat_is_down("a") is False


def test_detector_error_is_not_down_and_is_recorded(monkeypatch):
    def boom(s):
        raise RuntimeError("detector exploded")
    monkeypatch.setattr(mr, "_detector_status", boom)
    errs = []
    assert mr.seat_is_down("a", errors=errs) is False
    assert errs and errs[0][0] == "a"


def test_probe_is_cached_once_per_recipient_per_cycle(monkeypatch):
    calls = []
    monkeypatch.setattr(mr, "_detector_status", lambda s: calls.append(s) or _status("stopped"))
    cache = {}
    for _ in range(3):
        assert mr.seat_is_down("a", cache=cache)
    assert calls == ["a"]


def test_page_goes_to_escalation_and_owner_with_the_facts(sent):
    state = {}
    anchor = mr.mark_seat_down(state, "a", T + 1000.0)
    assert mr.page_seat_down(state, "a", 3, T + 1000.0 + 3900, anchor) is True
    assert [t for t, _, _ in sent] == ["lead-a", OWNER]
    subject, body = sent[0][1], sent[1][2]
    assert "[DOWN] a" in subject and "3 message(s) held" in subject and "1h05m" in subject
    assert "PENDING" in body and "Also told: lead-a" in body


def test_page_is_throttled_but_never_latched_off(sent):
    state = {}
    anchor = mr.mark_seat_down(state, "a", T + 0.0)
    assert mr.page_seat_down(state, "a", 1, T + 10.0, anchor)
    assert not mr.page_seat_down(state, "a", 1, T + 10.0 + mr.DOWN_PAGE_REPEAT_S - 1, anchor)
    assert mr.page_seat_down(state, "a", 1, T + 10.0 + mr.DOWN_PAGE_REPEAT_S, anchor)


def test_owner_hop_is_deduped_on_the_same_condition(sent):
    state = {}
    anchor = mr.mark_seat_down(state, "a", T + 0.0)
    mr.page_seat_down(state, "a", 1, T + 10.0, anchor)
    mr.page_seat_down(state, "a", 1, T + 10.0 + mr.DOWN_PAGE_REPEAT_S, anchor)
    owners = [t for t, _, _ in sent if t == OWNER]
    agents = [t for t, _, _ in sent if t == "lead-a"]
    assert len(agents) == 2 and len(owners) == 1


def test_anchor_is_first_seen_and_recovery_notifies_once(sent):
    state = {}
    assert mr.mark_seat_down(state, "a", T + 100.0) == T + 100.0
    assert mr.mark_seat_down(state, "a", T + 500.0) == T + 100.0
    mr.page_seat_down(state, "a", 1, T + 500.0, T + 100.0)
    sent.clear()
    mr.clear_seat_down(state, "a", now=T + 700.0)
    assert "a" not in state
    assert len(sent) == 1 and sent[0][0] == OWNER and "[RECOVERED] a" in sent[0][1]
    mr.clear_seat_down(state, "a", now=T + 800.0)          # nothing on record: silent
    assert len(sent) == 1


def test_owner_is_reached_when_the_agent_hop_fails_or_the_seam_breaks(monkeypatch):
    out = []
    monkeypatch.setattr(mr, "log", lambda *a, **k: None)

    def flaky(to, s, b):
        if to != OWNER:
            raise RuntimeError("hop down")
        out.append((to, b))
    monkeypatch.setattr(mr, "_send_page", flaky)
    monkeypatch.setattr(mr, "escalation_targets", lambda seat: ["lead-a", OWNER])
    mr.page_seat_down({}, "a", 1, T + 10.0, T + 0.0)
    assert out and "agent hop FAILED" in out[-1][1]

    def broken(seat):
        raise mr.EscalationSeamBroken("wrong shape")
    monkeypatch.setattr(mr, "escalation_targets", broken)
    mr.page_seat_down({}, "b", 1, T + 10.0, T + 0.0)
    assert "ESCALATION FAILURE" in out[-1][1] and "BROKEN" in out[-1][1]


def test_detector_health_pages_once_after_consecutive_blind_cycles(sent):
    state = {}
    for i in range(mr.DOWN_DETECTOR_BLIND_CYCLES - 1):
        assert not mr.note_detector_health(state, 2, 2, T + float(i), "err")
    assert mr.note_detector_health(state, 2, 2, T + 100.0, "err")
    assert [t for t, _, _ in sent] == ["gm", OWNER]
    assert not mr.note_detector_health(state, 2, 2, T + 101.0, "err")      # throttled
    assert not mr.note_detector_health(state, 2, 1, T + 102.0, None)       # one seat's error: not blind
    assert state[mr.DETECTOR_KEY]["consecutive"] == 0


def test_down_state_round_trips_and_tolerates_a_bad_file(tmp_path, monkeypatch):
    monkeypatch.setattr(mr, "DOWN_FILE", tmp_path / "state" / "downs.json")
    assert mr.load_downs() == {}
    mr.save_downs({"a": {"first_seen": 1.0}})
    assert mr.load_downs() == {"a": {"first_seen": 1.0}}
    (tmp_path / "state" / "downs.json").write_text("{not json")
    assert mr.load_downs() == {}


def test_loop_pages_down_before_holding_and_persists():
    src = inspect.getsource(mr.main)
    idle = src.index("if not _idle:")
    down = src.index("if seat_is_down(session, cache=_down_cache, errors=_down_errors):")
    hold = src.index('"not-idle", now', idle)
    assert idle < down < hold
    assert src.index("note_detector_health(") < src.index("save_downs(down_state)")
    assert "down_state = load_downs()" in src


# ---- a retired generation is not DOWN: the swap ended it (gm msg_71f8f4d6, 12-03) -----------------------------

def _registry(tmp_path, rows):
    import sqlite3
    db = tmp_path / "orchestra-registry.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE generations (id INTEGER PRIMARY KEY, root TEXT, generation INTEGER, retired_at TEXT)")
    c.executemany("INSERT INTO generations (root, generation, retired_at) VALUES (?,?,?)", rows)
    c.commit(); c.close()
    return str(db)


def test_a_retired_generation_session_is_never_paged(sent, monkeypatch, tmp_path):
    db = _registry(tmp_path, [("seat-x", 81, "2026-12-02T23:24:21Z"), ("seat-x", 82, None),
                              ("grok-canary-rotation-20261203", 2, "2026-12-03T00:51:40Z")])
    monkeypatch.setattr(mr, "_registry_db_path", lambda: db)
    for retired in ("seat-x-g81", "grok-canary-rotation-20261203-g2", "seat-x-gen81"):
        assert mr.page_seat_down({}, retired, 3, T, T - 600) is False
    assert sent == []
    # the live generation, a bare root and a name the DB does not know still page, to the lead and the owner
    for live in ("seat-x-g82", "seat-x", "seat-x-g99"):
        sent.clear()
        assert mr.page_seat_down({}, live, 3, T, T - 600) is True
        assert [to for to, _s, _b in sent] == ["lead-a", OWNER]


def test_an_unreadable_registry_pages_as_before(sent, monkeypatch, tmp_path):
    monkeypatch.setattr(mr, "_registry_db_path", lambda: str(tmp_path / "missing" / "orchestra-registry.db"))
    assert mr.page_seat_down({}, "seat-x-g81", 3, T, T - 600) is True
    assert [to for to, _s, _b in sent] == ["lead-a", OWNER]


# ---- a promoted green's boot alias is not DOWN: the swap is renaming its pane (gm msg_1121ecc1, 12-03) -----------

def _registry_with_canonical(tmp_path, gens, canonical):
    """gens: (id, root, generation, promoted_at, retired_at); canonical: (root, generation_id, tmux_session)."""
    import sqlite3
    db = tmp_path / "orchestra-registry.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE generations (id INTEGER PRIMARY KEY, root TEXT, generation INTEGER, promoted_at TEXT, "
              "retired_at TEXT)")
    c.execute("CREATE TABLE canonical (root TEXT PRIMARY KEY, generation_id INTEGER, tmux_session TEXT, status TEXT)")
    c.executemany("INSERT INTO generations VALUES (?,?,?,?,?)", gens)
    c.executemany("INSERT INTO canonical VALUES (?,?,?, 'online')", canonical)
    c.commit(); c.close()
    return str(db)


def _iso(epoch):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def test_a_just_promoted_boot_alias_is_never_paged(sent, monkeypatch, tmp_path):
    # The real case: gm-context-writer-g7 promoted at T-1, its pane renamed to gm-context-writer.
    db = _registry_with_canonical(tmp_path, [(2378, "gm-context-writer", 6, _iso(T - 9000), _iso(T - 1)),
                                             (2379, "gm-context-writer", 7, _iso(T - 1), None)],
                                  [("gm-context-writer", 2379, "gm-context-writer")])
    monkeypatch.setattr(mr, "_registry_db_path", lambda: db)
    monkeypatch.setattr(mr, "_detector_status", lambda s: _status("stopped"))   # even if the root read down
    assert mr.page_seat_down({}, "gm-context-writer-g7", 1, T, T) is False
    # still in the grace window, even before the canonical row is repointed to the root
    (tmp_path / "b").mkdir()
    db2 = _registry_with_canonical(tmp_path / "b", [(1, "seat-y", 3, _iso(T - 120), None)],
                                   [("seat-y", 1, "seat-y-g3")])
    monkeypatch.setattr(mr, "_registry_db_path", lambda: db2)
    assert mr.page_seat_down({}, "seat-y-g3", 1, T, T) is False
    assert sent == []


def test_after_the_grace_a_promoted_alias_pages_only_when_its_live_session_is_down(sent, monkeypatch, tmp_path):
    db = _registry_with_canonical(tmp_path, [(10, "seat-z", 4, _iso(T - 3600), None)], [("seat-z", 10, "seat-z")])
    monkeypatch.setattr(mr, "_registry_db_path", lambda: db)
    live = {"seat-z": _status("idle", True)}
    monkeypatch.setattr(mr, "_detector_status", lambda s: live.get(s, _status("stopped")))
    assert mr.page_seat_down({}, "seat-z-g4", 2, T, T - 60) is False     # the seat answers as seat-z
    assert sent == []
    live["seat-z"] = _status("stopped")                                   # the seat itself is down: page
    assert mr.page_seat_down({}, "seat-z-g4", 2, T, T - 60) is True
    assert [to for to, _s, _b in sent] == ["lead-a", OWNER]


def test_a_green_that_is_not_the_head_still_pages(sent, monkeypatch, tmp_path):
    # seat-w-g9 is a booting green (not canonical, not retired): a dead green is a real outage.
    db = _registry_with_canonical(tmp_path, [(20, "seat-w", 8, _iso(T - 7200), None), (21, "seat-w", 9, None, None)],
                                  [("seat-w", 20, "seat-w")])
    monkeypatch.setattr(mr, "_registry_db_path", lambda: db)
    assert mr.page_seat_down({}, "seat-w-g9", 1, T, T - 60) is True
    assert [to for to, _s, _b in sent] == ["lead-a", OWNER]
