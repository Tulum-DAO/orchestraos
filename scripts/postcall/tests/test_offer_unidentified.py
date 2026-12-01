"""An item whose counterpart is unidentified (Shaw tells someone on one call what he will do for a
person from another call) gets no offer: an agent cannot act for an unknown person, and the card
would name the recording. It is its own row for "someone you mentioned" and never joins another
person's row by text similarity. All data is synthetic."""
import json
import time

import pytest

from accountability import ledger as acct
from postcall import effects, ledger, pipeline

from . import _calls

FAMILY = "Call With Family About Work"
FIRST = "I'll hold the follow-up call with Michael next week."
TOLD = "I told him I'd hold the follow-up call with Michael next week."
NOW = 1796200000    # 2026-12-02, mid-morning local: outside quiet hours


@pytest.fixture(autouse=True)
def register_mode(monkeypatch):
    monkeypatch.setenv("POSTCALL_CARDS", "register")


@pytest.fixture
def world(tmp_path):
    w = effects.Recorder()
    w.register_path = str(tmp_path / "register" / "obligations.db")
    return w


@pytest.fixture
def led(tmp_path):
    return ledger.Ledger(str(tmp_path / "ledger.db"))


def _item(quote, counterpart, text, **kw):
    return _calls.item(quote, counterpart=counterpart, text=text, deliverable="follow-up call", operation="hold",
                       action_type="meeting", **kw)


def _process(led, world, monkeypatch, items, **kw):
    _calls.verified(monkeypatch)
    call, ex = _calls.call(items, **kw)
    return pipeline.process(call, ledger=led, extractor=ex, effects=world)


def _told_on_another_call(led, world, monkeypatch, text="Hold the follow-up call with Michael"):
    return _process(led, world, monkeypatch, [
        _item(TOLD, "unidentified", text, agent_takeable=True,
              agent_work="draft an agenda for the follow-up call with Michael")],
        call_id="pocket:c2", content_hash="h2", when="2026-11-25T19:00:00Z", title=FAMILY)


def test_unidentified_item_is_its_own_row_even_beside_the_same_work(led, world, monkeypatch):
    # Text similarity across people merged different work in review ("proposal to the landlord" /
    # "to the investor"), so an unidentified item never joins another person's row: its own row, no offer.
    _process(led, world, monkeypatch, [_item(FIRST, "Michael", "Hold the follow-up call with Michael next week")])
    assert _told_on_another_call(led, world, monkeypatch).status == "recorded"
    rows = {r["person"]: r for r in acct.open_obligations(path=world.register_path)}
    assert set(rows) == {"Michael", "someone you mentioned"}
    assert acct.attach_log(rows["Michael"]["id"], path=world.register_path) == []
    (b,) = [e for e in led.effects() if e["kind"] == "obligation" and e["call_id"] == "pocket:c2"]
    payload = json.loads(b["payload_json"])
    assert payload["offer"] is None and payload["person"] == "someone you mentioned"
    pipeline.file_register(led, world, now=NOW)
    assert [e for e in world.sent if e.kind == "offer"] == []


def test_unmatched_unidentified_item_is_a_new_row_for_someone_you_mentioned(led, world, monkeypatch):
    _process(led, world, monkeypatch, [_item(FIRST, "Michael", "Hold the follow-up call with Michael next week")])
    _told_on_another_call(led, world, monkeypatch, text="Send the revised proposal to the landlord")
    rows = {r["person"]: r for r in acct.open_obligations(path=world.register_path)}
    assert set(rows) == {"Michael", "someone you mentioned"}
    new = rows["someone you mentioned"]
    assert new["offer"] is None and new["owning_agent"] is None
    assert FAMILY not in new["person"]
    pipeline.file_register(led, world, now=NOW)
    assert [e for e in world.sent if e.kind == "offer"] == []


def test_unidentified_item_does_not_join_a_row_older_than_14_days(led, world, monkeypatch):
    old = acct.record(person="Michael", what="Hold the follow-up call with Michael next week",
                      direction="promised", source="message", source_ref="msg:old-1",
                      now=int(time.time()) - 15 * 86400, path=world.register_path)
    _told_on_another_call(led, world, monkeypatch)
    rows = acct.open_obligations(path=world.register_path)
    assert len(rows) == 2
    assert acct.attach_log(old["id"], path=world.register_path) == []
    assert {r["person"] for r in rows} == {"Michael", "someone you mentioned"}


def test_an_old_row_for_someone_you_mentioned_is_not_joined_by_its_label(led, world, monkeypatch):
    # The neutral label is shared by every unidentified row: it must not become a match key that
    # skips the 14-day window.
    old = acct.record(person="someone you mentioned", what="Hold the follow-up call with Michael next week",
                      direction="promised", source="postcall", source_ref="pocket:old#1",
                      now=int(time.time()) - 15 * 86400, path=world.register_path)
    _told_on_another_call(led, world, monkeypatch)
    rows = acct.open_obligations(path=world.register_path)
    assert len(rows) == 2
    assert acct.attach_log(old["id"], path=world.register_path) == []


@pytest.mark.parametrize("theirs,ours", [
    ("Send the revised proposal to Acme", "Send the revised proposal to Globex"),
    ("Send the revised proposal to the landlord", "Send the revised proposal to the investor"),
])
def test_unidentified_item_never_joins_similar_work_for_another_party(led, world, monkeypatch, theirs, ours):
    acct.record(person="Dana", what=theirs, direction="promised", source="message", source_ref="msg:1",
                path=world.register_path)
    _told_on_another_call(led, world, monkeypatch, text=ours)
    assert sorted(r["what"] for r in acct.open_obligations(path=world.register_path)) == sorted([theirs, ours])
