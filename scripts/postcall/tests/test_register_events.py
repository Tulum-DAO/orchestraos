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
