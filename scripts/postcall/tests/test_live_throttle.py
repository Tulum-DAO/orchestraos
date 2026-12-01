"""Live throttle (gm msg_56a3dfe7, 11-30): post-call cards keep intake's caps. At most 5 calls get a
card per Tulum day, and none lands 22:00-07:30 Tulum. A held card stays planned (no attempt is
counted) and goes out on the first sweep that is allowed. Only the live adapter is throttled;
shadow and test adapters never are. Other effect kinds are never held."""
import datetime as dt

import pytest

from postcall import effects, ledger
from postcall.effects import Effect

TULUM = dt.timezone(dt.timedelta(hours=-5))


class LiveLike(effects.Recorder):
    throttled = True


@pytest.fixture
def led(tmp_path):
    return ledger.Ledger(str(tmp_path / "ledger.db"))


def _at(monkeypatch, hh, mm=0, day=2):
    when = dt.datetime(2026, 12, day, hh, mm, tzinfo=TULUM)
    monkeypatch.setattr(ledger, "_now", lambda: when.astimezone(dt.timezone.utc).isoformat(timespec="seconds"))


def _card(call, page=1):
    return Effect(effect_id=f"card:pocket:{call}:r0:p{page}", kind="card", payload={"title": call})


def test_quiet_hours_hold_a_card_without_counting_an_attempt(led, monkeypatch):
    _at(monkeypatch, 23, 0)
    world = LiveLike()
    led.plan(_card("a"), call_id="pocket:a")
    led.run_pending(world)
    assert world.sent == []
    row = led.effects()[0]
    assert (row["state"], row["attempts"]) == ("planned", 0)
    _at(monkeypatch, 7, 31, day=3)
    led.run_pending(world)
    assert [e.effect_id for e in world.sent] == ["card:pocket:a:r0:p1"]


@pytest.mark.parametrize("hh,mm,held", [(21, 59, False), (22, 0, True), (3, 0, True), (7, 29, True), (7, 30, False)])
def test_quiet_window_edges(led, monkeypatch, hh, mm, held):
    _at(monkeypatch, hh, mm)
    world = LiveLike()
    led.plan(_card("a"), call_id="pocket:a")
    led.run_pending(world)
    assert (world.sent == []) is held


def test_at_most_five_calls_carded_per_tulum_day(led, monkeypatch):
    _at(monkeypatch, 10)
    world = LiveLike()
    for n in range(7):
        led.plan(_card(f"c{n}"), call_id=f"pocket:c{n}")
    led.run_pending(world)
    assert len(world.sent) == 5
    held = [r for r in led.effects() if r["state"] == "planned"]
    assert len(held) == 2 and all(r["attempts"] == 0 for r in held)
    _at(monkeypatch, 8, 0, day=3)                    # next Tulum day
    led.run_pending(world)
    assert len(world.sent) == 7


def test_a_second_page_of_an_already_carded_call_is_not_capped(led, monkeypatch):
    _at(monkeypatch, 10)
    world = LiveLike()
    for n in range(5):
        led.plan(_card(f"c{n}"), call_id=f"pocket:c{n}")
    led.run_pending(world)
    led.plan(_card("c0", page=2), call_id="pocket:c0")
    led.run_pending(world)
    assert "card:pocket:c0:r0:p2" in [e.effect_id for e in world.sent]


def test_shadow_and_test_adapters_are_never_throttled(led, monkeypatch):
    _at(monkeypatch, 23)
    world = effects.Recorder()
    for n in range(7):
        led.plan(_card(f"c{n}"), call_id=f"pocket:c{n}")
    led.run_pending(world)
    assert len(world.sent) == 7


def test_non_card_effects_are_never_held(led, monkeypatch):
    _at(monkeypatch, 23)
    world = LiveLike()
    led.plan(Effect(effect_id="task:pocket:a:1", kind="task", payload={}), call_id="pocket:a")
    led.run_pending(world)
    assert [e.effect_id for e in world.sent] == ["task:pocket:a:1"]


def test_live_adapter_is_marked_throttled():
    assert getattr(effects.Live, "throttled", False) is True
    assert not getattr(effects.Shadow, "throttled", False)
