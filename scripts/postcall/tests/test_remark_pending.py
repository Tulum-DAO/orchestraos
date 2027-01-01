"""The sweep's post-run re-mark puts a row back on its card only to repair a crash between the card's confirm and the
register mark: never onto a card that was retired, expired or answered. A row a retire freed (open, no card, no
offer: the owner's own tracking line) stays free. All data is synthetic."""
import pytest

from accountability import ledger as acct
from postcall import pipeline

from .test_offer_groups import NOW, RHEA, _process, _rows, grouping_on, led, world  # noqa: F401


@pytest.fixture(autouse=True)
def no_grouping(monkeypatch, grouping_on):                   # noqa: F811
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")


def _one_card(led, world, monkeypatch):
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    (offer,) = [e for e in world.sent if e.kind == "offer"]
    return offer.payload["obligation"], world.find(offer)


@pytest.mark.parametrize("status", ["retired", "expired", "discarded_by_author"])
def test_a_row_freed_from_a_card_that_can_no_longer_be_answered_stays_free(led, world, monkeypatch, status):
    oid, card = _one_card(led, world, monkeypatch)
    world.answers[card] = (status, None)
    acct._set(oid, world.register_path, status="open", card_id=None, offer=None)   # what the retire meant
    for n in range(1, 4):
        pipeline.file_register(led, world, now=NOW + 300 * n)
    row = acct.get(oid, path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None)
    assert len([e for e in world.sent if e.kind == "offer"]) == 1


def test_a_crash_between_confirm_and_mark_is_still_repaired_onto_a_pending_card(led, world, monkeypatch):
    oid, card = _one_card(led, world, monkeypatch)
    acct._set(oid, world.register_path, status="open", card_id=None)   # the mark never landed
    pipeline.file_register(led, world, now=NOW + 300)
    row = acct.get(oid, path=world.register_path)
    assert (row["status"], row["card_id"]) == ("offered", card)
    assert len([e for e in world.sent if e.kind == "offer"]) == 1


def test_a_member_freed_from_a_retired_group_card_stays_free(led, world, monkeypatch):
    from .test_offer_groups import FakeCli, _one_job
    monkeypatch.setenv("POSTCALL_OFFER_GROUPS", "1")
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    (offer,) = [e for e in world.sent if e.kind == "offer"]
    world.answers[world.find(offer)] = ("retired", None)
    member = offer.payload["members"][0]
    acct._set(member, world.register_path, status="open", card_id=None, offer=None)
    pipeline.file_register(led, world, now=NOW + 300)
    row = acct.get(member, path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None)
