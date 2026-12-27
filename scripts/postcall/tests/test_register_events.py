"""A carded meeting whose time has passed is retired once, never re-pushed."""
from accountability import ledger as acct
from postcall import pipeline

from .test_register_switch import NOW, led, world  # noqa: F401


def test_an_open_passed_event_with_an_offer_gets_no_card(led, world):
    row = acct.record(person="Dana Reyes", what="Attend the review with Dana", direction="promised",
                      source="postcall", source_ref="pocket:c1#src_open", by_when="2026-11-01 15:00",
                      offer="want an agent to attend?", owning_agent="gm", event=True,
                      path=world.register_path)
    pipeline.file_register(led, world, now=NOW)
    assert [e for e in led.effects() if e["kind"] == "offer"] == []
    assert [e for e in world.sent if e.kind == "offer"] == []
    assert acct.get(row["id"], path=world.register_path)["status"] == "done"


def test_a_passed_event_plans_one_retire_and_a_second_sweep_plans_nothing(led, world):
    row = acct.record(person="Dana Reyes", what="Attend the review with Dana", direction="promised",
                      source="postcall", source_ref="pocket:c1#src_event", by_when="2026-11-01 15:00",
                      offer="want an agent to attend?", owning_agent="gm", event=True,
                      path=world.register_path)
    acct.mark_offered(row["id"], "apr_event", path=world.register_path)
    pipeline.file_register(led, world, now=NOW)
    retires = [e for e in led.effects() if e["kind"] == "retire"]
    assert [e["effect_id"] for e in retires] == [f"retire-event:{row['id']}"]
    assert retires[0]["state"] == "confirmed"
    assert "recording" in __import__("json").loads(retires[0]["payload_json"])["reason"]
    assert [e for e in world.sent if e.kind == "repush"] == []
    assert acct.get(row["id"], path=world.register_path)["status"] == "done"
    pipeline.file_register(led, world, now=NOW)
    assert [e["effect_id"] for e in led.effects() if e["kind"] == "retire"] == [f"retire-event:{row['id']}"]
    assert [e for e in world.sent if e.kind == "repush"] == []


class _LiveLikeWorld:
    """Reads a card the way the live adapter does: card_answers() knows questionnaires only, so an apr_
    offer card is "missing" there; request_answer() is what reads it."""

    def __init__(self, world, answers=None):
        self._w, self._answers = world, answers or {}

    def __getattr__(self, name):
        return getattr(self._w, name)

    def card_answers(self, qid):
        return ("missing", {}) if qid.startswith("apr_") else self._w.card_answers(qid)

    def request_answer(self, rid):
        return self._answers.get(rid, ("pending", None))


def _passed_event(world, ref):
    row = acct.record(person="Dana Reyes", what="Attend the review with Dana", direction="promised",
                      source="postcall", source_ref=ref, by_when="2026-11-01 15:00",
                      offer="want an agent to attend?", owning_agent="gm", event=True, path=world.register_path)
    acct.mark_offered(row["id"], "apr_event", path=world.register_path)
    return row


def test_a_passed_events_pending_offer_card_is_retired_as_the_live_adapter_reads_it(led, world):
    row = _passed_event(world, "pocket:c1#src_live")
    pipeline.file_register(led, _LiveLikeWorld(world), now=NOW)
    assert [e["effect_id"] for e in led.effects() if e["kind"] == "retire"] == [f"retire-event:{row['id']}"]


def test_a_passed_events_answered_offer_card_is_left_alone(led, world):
    _passed_event(world, "pocket:c1#src_answered")
    pipeline.file_register(led, _LiveLikeWorld(world, {"apr_event": ("resumed", 1)}), now=NOW)
    assert [e for e in led.effects() if e["kind"] == "retire"] == []
