"""Shared helpers for the reminder tests, and a freed owed row staying free.

Since gm msg_cfa1b79f no sweep plans or sends a repush (test_register_remind_quiet.py has the reminder
rules). All data is synthetic."""
import pytest

from accountability import ledger as acct
from postcall import pipeline

from .test_register_switch import NOW, World, _process, _two_items, led, register_mode, world  # noqa: F401

DAY = 86400
LATER = NOW + 30 * DAY      # long past the row's by-when


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """The ledger's clock follows the sweep's `now`, so "went out at" is test time."""
    import datetime as dt

    from postcall import ledger as pledger
    t = {"now": NOW}
    monkeypatch.setattr(pledger, "_now", lambda: dt.datetime.fromtimestamp(t["now"], dt.timezone.utc)
                        .isoformat(timespec="seconds"))
    real = pipeline.file_register

    def file_register(led, world, *, now=None):
        t["now"] = now
        return real(led, world, now=now)
    monkeypatch.setattr(pipeline, "file_register", file_register)
    return t


class RepushWorld(World):
    """A repush puts the card back to pending: its earlier answer is cleared."""

    def send(self, effect):
        if effect.kind == "repush":
            self.answers.pop(effect.payload["request"], None)
        return super().send(effect)


def _repushes(world, oid=None):
    """Repushes sent (for one row when oid is given: the owed row is overdue too and has its own)."""
    return [e for e in world.sent if e.kind == "repush" and oid in (None, e.payload["obligation"])]


def test_an_owed_row_freed_from_its_retired_reminder_card_stays_free(led, world, monkeypatch):
    """A retire turned the owed row into a tracking line (open, no card, no due): the post-run re-mark never puts it
    back on the retired reminder card, and no new reminder goes out."""
    _process(led, world, _two_items(), monkeypatch)
    pipeline.file_register(led, world, now=LATER)
    owed = next(r for r in acct.open_obligations(path=world.register_path) if r["direction"] == "owed")
    rem = next(e for e in world.sent if e.kind == "remind" and e.payload["obligation"] == owed["id"])
    world.answers[world.find(rem)] = ("retired", None)
    acct._set(owed["id"], world.register_path, status="open", card_id=None, by_when=None)
    for n in range(1, 4):
        pipeline.file_register(led, world, now=LATER + n * DAY)
    row = acct.get(owed["id"], path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None)
    assert [e.kind for e in world.sent].count("remind") == 1
