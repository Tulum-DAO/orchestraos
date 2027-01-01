"""The repush effect in the live adapter (approval.py repush, register rule 4a, retired as a planning rule).

Since gm msg_cfa1b79f no sweep plans a repush (test_register_remind_quiet.py has the reminder rules). What
stays is the adapter for a repush effect already in a ledger: the compare-and-set flags it passes, and
the refusals it maps to dropped / gone / retry. All data is synthetic."""
import os
import sqlite3

import pytest

from accountability import ledger as acct
from postcall import pipeline
from postcall.effects import Effect

from .test_live_sends import APPROVAL_CLI, _approval_row, _live
from .test_register_live import OFFER
from .test_register_switch import (NOW, World, _offered, _process, _two_items, led, register_mode,  # noqa: F401
                                   world)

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


# --- compare-and-set on the way out: the stamp we read, and a refusal that means "apply the answer" ---

STAMP = "2026-12-01T18:04:00+00:00"


class _Cli:
    def __init__(self, returncode, stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, "", stderr


def _repush_effect(**extra):
    payload = {"request": "apr_synthetic", "seq": 1, "title": "still open: send the pricing deck",
               "obligation": "obl_synthetic", "answered_at": None}
    payload.update(extra)
    return Effect("repush:obl_synthetic:s1", "repush", payload)


def _capture_repush(monkeypatch, result):
    from postcall import effects
    calls = []
    monkeypatch.setattr(effects._subprocess, "run", lambda argv, *a, **kw: calls.append(list(argv)) or result)
    return effects, calls


def test_repush_passes_if_answered_at_none_and_a_stamp(tmp_path, monkeypatch):
    monkeypatch.setenv("POSTCALL_APPROVAL_CLI", _cli_file(tmp_path, with_flag=True))
    effects, calls = _capture_repush(monkeypatch, _Cli(0))
    live = effects.Live()
    assert live.send(_repush_effect()).startswith("repush-apr_synthetic-s1")
    assert live.send(_repush_effect(answered_at=STAMP)).startswith("repush-apr_synthetic-s1")
    flags = [argv[argv.index("--if-answered-at") + 1] for argv in calls]
    assert flags == ["none", STAMP]


def test_an_answered_since_exit_drops_the_repush_and_does_not_retry(tmp_path, monkeypatch):
    from postcall import ledger
    effects, calls = _capture_repush(monkeypatch, _Cli(
        4, "REFUSED: answered-since: apr_synthetic was answered at 2026-12-01T18:05:00+00:00 ('Yes'), "
           "after you read it; apply that answer instead\n"))
    led = ledger.Ledger(str(tmp_path / "ledger.db"))
    led.plan(_repush_effect(), call_id=None)
    led.run_pending(effects.Live())
    row = led.effects()[0]
    assert row["state"] == "dropped" and row["attempts"] == 0
    ledger.Ledger(led.path).run_pending(effects.Live())   # the next sweep
    assert len(calls) == 1


def test_any_other_exit_4_fails_the_repush(tmp_path, monkeypatch):
    from postcall import ledger
    effects, calls = _capture_repush(monkeypatch, _Cli(
        4, "REFUSED: apr_synthetic changed under us: not repushed\n"))
    led = ledger.Ledger(str(tmp_path / "ledger.db"))
    led.plan(_repush_effect(), call_id=None)
    led.run_pending(effects.Live())
    row = led.effects()[0]
    assert row["state"] == "sent" and row["attempts"] == 1 and "repush failed rc=4" in row["last_error"]
    ledger.Ledger(led.path).run_pending(effects.Live())   # the next sweep retries a failure
    assert len(calls) == 2 and ledger.Ledger(led.path).effects()[0]["attempts"] == 2


# --- the live adapter, against the fenced scratch approvals DB with the real CLI ------------------

def _cli_has_repush():
    with open(APPROVAL_CLI) as f:
        return '"repush"' in f.read()


@pytest.mark.skipif(not _cli_has_repush(), reason="approval.py repush lands with PR #783")
def test_a_repush_reopens_the_same_card_with_the_new_title(request, monkeypatch):
    live = _live(request, monkeypatch, APPROVAL_CLI)
    rid = live.send(Effect("offer:obl_000000000009", "offer", {**OFFER, "obligation": "obl_000000000009"}))
    with sqlite3.connect(os.environ["APPROVAL_DB_PATH"]) as c:
        c.execute("UPDATE approval_requests SET status='resumed', option_n=2, answer='Not now', "
                  "resume_acked_at='2026-12-02T15:00:00+00:00' WHERE id=?", (rid,))
    rp = Effect("repush:obl_000000000009:s1", "repush", {"request": rid, "seq": 1, "obligation": "obl_000000000009",
                                                          "title": "still open: Send Dana the pricing deck"})
    assert live.find(rp) is None
    assert live.card_has_new_answer(rid) is False            # that answer was acked
    assert live.send(rp).startswith(f"repush-{rid}-s1")
    row = _approval_row(rid)
    assert row["status"] == "pending" and row["question"] == "still open: Send Dana the pricing deck"
    assert live.request_answer(rid) == ("pending", None)
    assert live.find(rp) == f"repush-{rid}-s1-deferred"     # found later: the cadence waits for notified_at
    assert live.send(rp).startswith(f"repush-{rid}-s1")      # the same seq again is a no-op retry
    assert live.card_seq(rid) == 1
    # The old answer's ack, still pending from before the repush, is history now: it never acks seq 1.
    old_ack = Effect(f"rack:{rid}", "rack", {"request": rid})
    assert live.find(old_ack) == f"rack-{rid}-superseded" and live.send(old_ack) == f"rack-{rid}-superseded"
    assert _approval_row(rid)["resume_acked_at"] is None
    new_ack = Effect(f"rack:{rid}:s1", "rack", {"request": rid, "seq": 1})
    assert live.find(new_ack) is None
    with sqlite3.connect(os.environ["APPROVAL_DB_PATH"]) as c:
        c.execute("UPDATE approval_requests SET status='resumed', option_n=1, answer='Yes' WHERE id=?", (rid,))
    assert live.card_has_new_answer(rid) is True             # a repush now would wipe this Yes



# --- a card that can never be re-pushed (retired, closed elsewhere) is not re-planned ----------------

def _cli_file(tmp_path, with_flag):
    """A stand-in approval CLI path: only its text is read, to see whether it knows --if-answered-at."""
    p = tmp_path / ("approval_flag.py" if with_flag else "approval_old.py")
    p.write_text('rp.add_argument("--if-answered-at")\n' if with_flag else 'rp.add_argument("--seq")\n')
    return str(p)


def test_repush_leaves_out_if_answered_at_when_the_cli_does_not_know_it(tmp_path, monkeypatch):
    monkeypatch.setenv("POSTCALL_APPROVAL_CLI", _cli_file(tmp_path, with_flag=False))
    effects, calls = _capture_repush(monkeypatch, _Cli(0))
    assert effects.Live().send(_repush_effect(answered_at=STAMP)).startswith("repush-apr_synthetic-s1")
    assert "--if-answered-at" not in calls[0]


def test_a_retired_card_refusal_marks_the_repush_gone_and_does_not_retry(tmp_path, monkeypatch):
    from postcall import ledger
    effects, calls = _capture_repush(monkeypatch, _Cli(
        4, "REFUSED: apr_synthetic is retired; only a pending or resumed card can be repushed\n"))
    led = ledger.Ledger(str(tmp_path / "ledger.db"))
    led.plan(_repush_effect(), call_id=None)
    led.run_pending(effects.Live())
    row = led.effects()[0]
    assert row["state"] == "gone" and row["attempts"] == 0
    ledger.Ledger(led.path).run_pending(effects.Live())   # the next sweep
    assert len(calls) == 1


def test_an_answer_still_being_handed_over_is_a_retry_not_gone(tmp_path, monkeypatch):
    from postcall import ledger
    effects, calls = _capture_repush(monkeypatch, _Cli(
        4, "REFUSED: apr_synthetic is answered: its answer is still being handed to the author; repush after "
           "it is resumed; only a pending or resumed card can be repushed\n"))
    led = ledger.Ledger(str(tmp_path / "ledger.db"))
    led.plan(_repush_effect(), call_id=None)
    led.run_pending(effects.Live())
    row = led.effects()[0]
    assert row["state"] == "sent" and row["attempts"] == 1


def test_a_gone_repush_is_reported_by_the_ledger(tmp_path, monkeypatch):
    from postcall import ledger
    effects, _ = _capture_repush(monkeypatch, _Cli(
        4, "REFUSED: apr_synthetic is retired; only a pending or resumed card can be repushed\n"))
    led = ledger.Ledger(str(tmp_path / "ledger.db"))
    led.plan(_repush_effect(), call_id=None)
    led.run_pending(effects.Live())
    assert [g["effect_id"] for g in led.gone_effects()] == ["repush:obl_synthetic:s1"]
    assert led.failed_effects() == []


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
