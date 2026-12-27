"""Old reminders go quiet (gm msg_bc4cb48e, after a reminder card was re-sent seven times).

A reminder card is re-sent at most REPUSH_MAX times, and never once its row's by-when is more than
REPUSH_STALE_AFTER_S past; the row stays open on the register either way. A chase whose same person
and same work already has a done or delivered row is closed as done instead of re-sent, with an
attach_log line naming that row. The cap is per card, never a quota: a new row still gets its first
card. All data is synthetic."""
import pytest

from accountability import ledger as acct
from postcall import pipeline

from .test_register_repush import DAY, RepushWorld, _repushes, clock  # noqa: F401
from .test_register_switch import NOW, _process, _two_items, led, register_mode  # noqa: F401


@pytest.fixture
def world(tmp_path):
    return RepushWorld(str(tmp_path / "register" / "obligations.db"))


def _owed(world):
    return next(r for r in acct.open_obligations(path=world.register_path) if r["direction"] == "owed")


def _carded_owed(led, world, monkeypatch, at=NOW, **call):
    """The owed row's first overdue reminder is its one card."""
    _process(led, world, _two_items(), monkeypatch, **call)
    pipeline.file_register(led, world, now=at)
    row = _owed(world)
    assert row["card_id"] and row["status"] == "offered"
    return row


def test_a_reminder_card_is_re_sent_at_most_twice_and_its_row_stays_open(led, world, monkeypatch):
    # Due 12-01, so every sweep here (to 12-14) is inside the 14 days: only the cap stops the third.
    row = _carded_owed(led, world, monkeypatch, when="2026-11-30T19:00:00Z")
    for n in range(1, 5):
        pipeline.file_register(led, world, now=NOW + n * (3 * DAY + 60))
    assert [e.payload["seq"] for e in _repushes(world, row["id"])] == [1, 2]
    after = acct.get(row["id"], path=world.register_path)
    assert after["status"] == "offered" and after["card_id"] == row["card_id"]
    assert row["id"] in {r["id"] for r in acct.open_obligations(path=world.register_path)}


def test_the_cap_never_stops_a_new_row_getting_its_first_card(led, world, monkeypatch):
    _carded_owed(led, world, monkeypatch)
    for n in range(1, 4):
        pipeline.file_register(led, world, now=NOW + n * (3 * DAY + 60))
    later = NOW + 10 * DAY
    acct.record(person="Lee Park", what="Lee sends the venue shortlist", direction="owed", source="postcall",
                source_ref="pocket:c9#1", ts=later - 3 * DAY, by_when="2026-12-10", path=world.register_path)
    pipeline.file_register(led, world, now=later)
    fresh = [e for e in world.sent if e.kind == "remind" and "venue shortlist" in e.payload["question"]]
    assert len(fresh) == 1


def test_no_re_send_once_the_by_when_is_more_than_fourteen_days_past(led, world, monkeypatch):
    row = _carded_owed(led, world, monkeypatch)
    due = acct.get(row["id"], path=world.register_path)["by_when"]
    assert due and due[:10] == "2026-11-25"          # "tomorrow" from the 11-24 call
    pipeline.file_register(led, world, now=NOW + 3 * DAY + 60)           # 12-05: 10 days past, re-sent
    pipeline.file_register(led, world, now=NOW + 12 * DAY)               # 12-14: 19 days past, quiet
    assert [e.payload["seq"] for e in _repushes(world, row["id"])] == [1]
    assert acct.get(row["id"], path=world.register_path)["status"] == "offered"


def _finished_twin(world, row, status="delivered"):
    """The same person's same work, recorded by another source as its own row, then finished."""
    twin = acct.record(person=row["person"], what=row["what"], direction=row["direction"], source="message",
                       source_ref="msg:twin-1", ts=1796000000, similar=False, path=world.register_path)["id"]
    if status == "delivered":
        acct.mark_delivered(twin, "apr_result", "https://example.test/done", path=world.register_path)
    else:
        acct.mark_done(twin, path=world.register_path)
    return twin


@pytest.mark.parametrize("status", ["delivered", "done"])
def test_a_carded_chase_whose_work_is_finished_closes_as_done_instead_of_re_sending(led, world, monkeypatch,
                                                                                    status):
    row = _carded_owed(led, world, monkeypatch)
    twin = _finished_twin(world, row, status)
    pipeline.file_register(led, world, now=NOW + 3 * DAY + 60)
    assert _repushes(world, row["id"]) == []
    assert acct.get(row["id"], path=world.register_path)["status"] == "done"
    log = acct.attach_log(row["id"], path=world.register_path)
    assert [(a["method"], a["source_ref"]) for a in log if a["method"] == "finished_twin"] == \
        [("finished_twin", twin)]
    retires = [e for e in world.sent if e.kind == "retire"]
    assert [e.payload["questionnaire"] for e in retires] == [row["card_id"]]


def test_an_uncarded_chase_whose_work_is_finished_gets_no_reminder_card(led, world, monkeypatch):
    _process(led, world, _two_items(), monkeypatch)
    row = _owed(world)
    _finished_twin(world, row)
    pipeline.file_register(led, world, now=NOW)
    assert [e for e in world.sent if e.kind == "remind"] == []
    assert acct.get(row["id"], path=world.register_path)["status"] == "done"


def test_a_finished_row_for_other_work_or_another_person_closes_nothing(led, world, monkeypatch):
    row = _carded_owed(led, world, monkeypatch)
    other = acct.record(person=row["person"], what="Dana books the venue walkthrough", direction="owed",
                        source="message", source_ref="msg:other", ts=1796000000, similar=False,
                        path=world.register_path)["id"]
    acct.mark_done(other, path=world.register_path)
    stranger = acct.record(person="Lee Park", what=row["what"], direction="owed", source="message",
                           source_ref="msg:lee", ts=1796000000, similar=False, path=world.register_path)["id"]
    acct.mark_done(stranger, path=world.register_path)
    pipeline.file_register(led, world, now=NOW + 3 * DAY + 60)
    assert [e.payload["seq"] for e in _repushes(world, row["id"])] == [1]
    assert acct.get(row["id"], path=world.register_path)["status"] == "offered"


def test_a_row_closed_as_a_twin_never_closes_a_later_one(led, world, monkeypatch):
    """Only real finished work counts: a chase closed against it does not roll its 14 days forward."""
    def row(day, ref, due):
        return acct.record(person="Lee Park", what="Lee sends the venue shortlist", direction="owed",
                           source="postcall", source_ref=ref, ts=1793491200 + day * DAY, by_when=due,
                           similar=False, path=world.register_path)["id"]
    first = row(0, "pocket:a#1", "2026-11-02")        # 11-01: the work that was really finished
    acct.mark_done(first, path=world.register_path)
    middle = row(13, "pocket:b#1", "2026-11-15")      # 11-14: 13 days on, the same work
    last = row(26, "pocket:c#1", "2026-11-28")        # 11-27: 26 days after the finished one
    pipeline.file_register(led, world, now=NOW)
    assert acct.get(middle, path=world.register_path)["status"] == "done"
    assert acct.get(last, path=world.register_path)["status"] == "offered"     # its own reminder card
    assert [e.payload["obligation"] for e in world.sent if e.kind == "remind"
            and e.payload["obligation"] == last] == [last]


def test_a_by_when_that_is_not_a_real_date_never_stops_the_sweep(led, world, monkeypatch):
    """The register takes any by-when string; one that is no real date is never "long past"."""
    row = _carded_owed(led, world, monkeypatch)
    acct._set(row["id"], world.register_path, by_when="2026-11-31 10:00")
    pipeline.file_register(led, world, now=NOW + 3 * DAY + 60)
    assert [e.payload["seq"] for e in _repushes(world, row["id"])] == [1]
