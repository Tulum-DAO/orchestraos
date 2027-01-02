"""An overdue row never re-pushes, retitles or files a second card (gm msg_cfa1b79f, as intake 3d40fed4).

A row on a card that other live rows still ride on gets one "Still open: <what>" note on that card (no
retitle, no notify). An offer he never took is moot once its date passes: the card retires quietly and the
row drops. A declined row is his own move: an only-you tracking line on the person's brief, and its card
retires if it is still pending. An owed row gets no reminder card (gm msg_d65b9593): one filed before that retires quietly at its next reminder,
and the row stays the "they owe you" line on the person's brief (open, no card, date kept) with a nudge draft.
All data is synthetic."""
import sqlite3

from accountability import ledger as acct
from postcall import nudge, pipeline

from .test_register_repush import DAY, LATER, clock  # noqa: F401
from .test_register_switch import (NOW, _offered, _process, _two_items, led, planted_reminder,  # noqa: F401
                                   register_mode, world)


def _carded_owed(led, world, monkeypatch):
    """The owed row on a reminder card filed before gm msg_d65b9593, reminded at LATER."""
    _process(led, world, _two_items(), monkeypatch)
    oid = _row(world, "owed")["id"]
    planted_reminder(led, world, oid, at=LATER)
    return acct.get(oid, path=world.register_path)


def _kinds(world, kind):
    return [e for e in world.sent if e.kind == kind]


def _row(world, direction):
    con = sqlite3.connect(world.register_path)
    con.row_factory = sqlite3.Row
    try:
        oid = con.execute("SELECT id FROM obligations WHERE direction=?", (direction,)).fetchone()[0]
    finally:
        con.close()
    return acct.get(oid, path=world.register_path)


def _only_you(world, oid):
    con = sqlite3.connect(world.register_path)
    try:
        return con.execute("SELECT only_you, source FROM person_row_class WHERE obligation_id=?", (oid,)).fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        con.close()


def test_an_offer_filed_after_its_date_is_not_retired_by_the_next_sweeps(led, world, monkeypatch):
    """Its first overdue sighting only starts the reminder clock: he gets REMINDER_EVERY_S to answer."""
    offer, apr = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    for n in range(3):
        pipeline.file_register(led, world, now=LATER + n * 3600)
    assert [e for e in _kinds(world, "retire") if e.payload["questionnaire"] == apr] == []   # the owed row's own card may go
    assert _kinds(world, "repush") == []
    row = acct.get(oid, path=world.register_path)
    assert (row["status"], row["card_id"], row["last_reminded_at"]) == ("offered", apr, LATER)


def test_an_overdue_offer_never_taken_retires_its_card_quietly_and_drops_the_row(led, world, monkeypatch):
    offer, apr = _offered(led, world, monkeypatch)
    for n in range(3):
        pipeline.file_register(led, world, now=LATER + n * (3 * DAY + 60))
    assert _kinds(world, "repush") == []
    (ret,) = [e for e in _kinds(world, "retire") if e.payload["questionnaire"] == apr]
    assert ret.payload["reason"] == "Its date has passed."
    assert acct.get(offer.payload["obligation"], path=world.register_path)["status"] == "dropped"
    assert _kinds(world, "offer") == [offer]


def test_an_overdue_declined_row_is_an_only_you_line_and_gets_no_card(led, world, monkeypatch):
    offer, apr = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    world.answers[apr] = ("resumed", 2)
    pipeline.apply_register_answers(led, world)
    assert acct.get(oid, path=world.register_path)["status"] == "declined"
    world.answers[apr] = ("answered", 2)
    for n in range(3):
        pipeline.file_register(led, world, now=LATER + n * (3 * DAY + 60))
    assert _kinds(world, "repush") == []
    assert [e for e in _kinds(world, "retire") if e.payload["questionnaire"] == apr] == []   # answered: stays
    assert tuple(_only_you(world, oid)) == (1, "reminder")
    row = acct.get(oid, path=world.register_path)
    assert row["status"] == "declined" and row["last_reminded_at"]


def test_a_declined_row_whose_card_is_still_pending_retires_it(led, world, monkeypatch):
    offer, apr = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    acct.mark_declined(oid, path=world.register_path)
    pipeline.file_register(led, world, now=LATER)
    (ret,) = [e for e in _kinds(world, "retire") if e.payload["questionnaire"] == apr]
    assert ret.payload["reason"] == "Tracked on the person's brief."
    assert tuple(_only_you(world, oid)) == (1, "reminder")


def test_an_owed_rows_reminder_card_retires_at_its_next_reminder_and_the_row_stays_tracked(led, world,
                                                                                           monkeypatch):
    owed = _carded_owed(led, world, monkeypatch)
    card = owed["card_id"]
    for n in range(1, 5):
        pipeline.file_register(led, world, now=LATER + n * (3 * DAY + 60))
    assert _kinds(world, "repush") == []
    assert len(_kinds(world, "remind")) == 1                    # the old card only: never a second one
    (ret,) = [e for e in _kinds(world, "retire") if e.payload["questionnaire"] == card]
    assert ret.payload["reason"] == "Tracked on the person's brief."
    row = acct.get(owed["id"], path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None) and row["by_when"] == owed["by_when"]
    assert nudge.get(acct, world.register_path, owed["id"])["text"]          # a draft is ready on the brief line


def test_an_overdue_row_on_a_card_others_ride_gets_one_still_open_note(led, world, monkeypatch):
    offer, apr = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    rider = acct.record(person="Dana Reyes", what="Send Dana the venue shortlist", direction="promised",
                        source="postcall", source_ref="pocket:rider#1", ts=NOW, similar=False,
                        path=world.register_path)["id"]
    acct._set(rider, world.register_path, status="offered", card_id=apr, by_when=None)
    for n in range(3):
        pipeline.file_register(led, world, now=LATER + n * (3 * DAY + 60))
    assert _kinds(world, "repush") == []
    assert [e for e in _kinds(world, "retire") if e.payload["questionnaire"] == apr] == []
    notes = [e for e in _kinds(world, "note") if e.payload["obligation"] == oid]
    assert [(e.payload["request"], e.payload["text"]) for e in notes] == \
        [(apr, f"Still open: {acct.get(oid, path=world.register_path)['what']}")]
    row = acct.get(oid, path=world.register_path)
    assert (row["status"], row["card_id"]) == ("offered", apr) and row["last_reminded_at"]


def test_the_live_adapter_sends_a_note_and_finds_it_on_the_card(tmp_path, monkeypatch):
    from postcall import effects
    from postcall.effects import Effect
    calls = []

    class _Cli:
        returncode, stdout, stderr = 0, "apr_synthetic\n", ""
    monkeypatch.setattr(effects._subprocess, "run", lambda argv, *a, **kw: calls.append(list(argv)) or _Cli())
    live = effects.Live.__new__(effects.Live)
    live.cli = "approval.py"
    eff = Effect("note-still-open:obl_synthetic", "note",
                 {"request": "apr_synthetic", "text": "Still open: send the pricing deck", "obligation": "obl_synthetic"})
    assert live.send(eff) == "note-apr_synthetic"
    (argv,) = calls
    assert argv[1:] == ["approval.py", "note", "--id", "apr_synthetic", "--from", effects.AUTHOR,
                        "--text", "Still open: send the pricing deck"]
    monkeypatch.setattr(live, "_ro", lambda path, sql, args: "Body\n\n— NOTE by postcall-dev: Still open: send the pricing deck")
    monkeypatch.setattr(live, "_db", lambda: str(tmp_path / "approvals.db"))
    assert live.find(eff) == "note-apr_synthetic"
    monkeypatch.setattr(live, "_ro", lambda path, sql, args: "Body only")
    assert live.find(eff) is None


# --- review round 1 (fenced Claude) -------------------------------------------------------------------

def _seen_overdue(led, world, monkeypatch):
    """An offered row past its date, first overdue sighting already stamped."""
    offer, apr = _offered(led, world, monkeypatch)
    pipeline.file_register(led, world, now=LATER)
    assert acct.get(offer.payload["obligation"], path=world.register_path)["last_reminded_at"] == LATER
    return offer.payload["obligation"], apr


def test_a_yes_not_applied_yet_is_never_overwritten_by_a_drop(led, world, monkeypatch):
    oid, apr = _seen_overdue(led, world, monkeypatch)
    world.answers[apr] = ("resumed", 1)          # tapped while the sweep was busy: not applied yet
    pipeline.file_register(led, world, now=LATER + 3 * DAY + 60)
    assert acct.get(oid, path=world.register_path)["status"] == "offered"
    assert [e for e in _kinds(world, "retire") if e.payload["questionnaire"] == apr] == []
    pipeline.apply_register_answers(led, world)
    assert acct.get(oid, path=world.register_path)["status"] == "handed"


def test_a_write_in_left_for_a_person_keeps_its_row(led, world, monkeypatch):
    oid, apr = _seen_overdue(led, world, monkeypatch)
    world.answers[apr] = ("resumed", 4)
    pipeline.apply_register_answers(led, world)
    pipeline.file_register(led, world, now=LATER + 3 * DAY + 60)
    assert acct.get(oid, path=world.register_path)["status"] != "dropped"


def test_a_failed_retire_never_puts_the_freed_owed_row_back_on_its_card(led, world, monkeypatch):
    owed = _carded_owed(led, world, monkeypatch)
    real = world.send

    def send(effect):
        if effect.kind == "retire":
            raise RuntimeError("approval.py retire failed rc=1: busy")
        return real(effect)
    monkeypatch.setattr(world, "send", send)
    pipeline.file_register(led, world, now=LATER + 3 * DAY + 60)
    row = acct.get(owed["id"], path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None) and row["by_when"] == owed["by_when"]


def test_a_repush_still_open_in_the_ledger_never_goes_out(led, world, monkeypatch):
    from postcall.effects import Effect
    offer, apr = _offered(led, world, monkeypatch)
    led.plan(Effect(f"repush:{offer.payload['obligation']}:s1", "repush",
                    {"request": apr, "seq": 1, "title": "still open: x", "obligation": offer.payload["obligation"]}),
             call_id=None)
    pipeline.file_register(led, world, now=NOW + 60)
    assert _kinds(world, "repush") == []
    assert [e["state"] for e in led.effects() if e["kind"] == "repush"] == ["obsolete"]


def test_a_card_gets_one_retire_when_one_row_drops_and_another_closes_as_finished(led, world, monkeypatch):
    oid, apr = _seen_overdue(led, world, monkeypatch)
    rider = acct.record(person="Dana Reyes", what="Dana gets the venue shortlist", direction="promised",
                        source="postcall", source_ref="pocket:rider#2", ts=NOW, similar=False,
                        path=world.register_path)["id"]
    acct._set(rider, world.register_path, status="offered", card_id=apr, by_when="2026-11-30",
              last_reminded_at=LATER)
    twin = acct.record(person="Dana Reyes", what="Dana gets the venue shortlist", direction="promised",
                       source="message", source_ref="msg:twin-2", ts=NOW, similar=False, path=world.register_path)["id"]
    acct.mark_done(twin, path=world.register_path)
    pipeline.file_register(led, world, now=LATER + 3 * DAY + 60)
    assert [e["effect_id"].split(":")[0] for e in led.effects()
            if e["kind"] == "retire" and __import__("json").loads(e["payload_json"])["questionnaire"] == apr] \
        in (["retire-overdue"], ["retire-finished"])


def test_an_owed_row_he_declined_is_never_reopened(led, world, monkeypatch):
    owed = _carded_owed(led, world, monkeypatch)
    acct.mark_declined(owed["id"], path=world.register_path)
    pipeline.file_register(led, world, now=LATER + 3 * DAY + 60)
    row = acct.get(owed["id"], path=world.register_path)
    assert (row["status"], row["card_id"]) == ("declined", owed["card_id"])


def test_a_rider_due_later_today_still_keeps_the_card_out(led, world, monkeypatch):
    import datetime as dt
    from zoneinfo import ZoneInfo
    offer, apr = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    at = LATER + 3 * DAY + 60
    local = dt.datetime.fromtimestamp(at, ZoneInfo(pipeline._owner_tz()))
    earlier_today = (local - dt.timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M")
    assert earlier_today[:10] == local.strftime("%Y-%m-%d")
    rider = acct.record(person="Dana Reyes", what="Send Dana the venue shortlist", direction="promised",
                        source="postcall", source_ref="pocket:rider#3", ts=NOW, similar=False,
                        path=world.register_path)["id"]
    acct._set(rider, world.register_path, status="offered", card_id=apr, by_when=earlier_today)
    acct._set(oid, world.register_path, what="  Send   the pricing deck  ", last_reminded_at=LATER)
    pipeline.file_register(led, world, now=at)
    assert [e for e in _kinds(world, "retire") if e.payload["questionnaire"] == apr] == []
    assert [e.payload["text"] for e in _kinds(world, "note") if e.payload["obligation"] == oid] == \
        ["Still open: Send the pricing deck"]


# --- review round 2 ---------------------------------------------------------------------------------

def test_a_moot_offer_drops_only_once_its_card_is_gone_so_a_late_yes_still_hands_it(led, world, monkeypatch):
    oid, apr = _seen_overdue(led, world, monkeypatch)
    real = world.send

    def send(effect):
        if effect.kind == "retire":
            raise RuntimeError("approval.py retire failed rc=1: busy")
        return real(effect)
    monkeypatch.setattr(world, "send", send)
    pipeline.file_register(led, world, now=LATER + 3 * DAY + 60)
    assert acct.get(oid, path=world.register_path)["status"] == "offered"     # retire planned, row kept
    world.answers[apr] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    assert acct.get(oid, path=world.register_path)["status"] == "handed"


def test_a_rider_still_inside_its_own_interval_keeps_the_card_out(led, world, monkeypatch):
    oid, apr = _seen_overdue(led, world, monkeypatch)
    rider = acct.record(person="Dana Reyes", what="Send Dana the venue shortlist", direction="promised",
                        source="postcall", source_ref="pocket:rider#4", ts=NOW, similar=False,
                        path=world.register_path)["id"]
    at = LATER + 3 * DAY + 60
    acct._set(rider, world.register_path, status="offered", card_id=apr, by_when="2026-12-20",
              last_reminded_at=at - DAY)                  # its own first overdue sighting was yesterday
    pipeline.file_register(led, world, now=at)
    assert [e for e in _kinds(world, "retire") if e.payload["questionnaire"] == apr] == []
    assert [e for e in _kinds(world, "note") if e.payload["obligation"] == oid] == []     # held silently
    assert acct.get(oid, path=world.register_path)["status"] == "offered"


def test_a_freed_owed_row_seen_again_with_a_date_gets_no_second_reminder_card(led, world, monkeypatch):
    owed = _carded_owed(led, world, monkeypatch)
    pipeline.file_register(led, world, now=LATER + 3 * DAY + 60)
    acct._set(owed["id"], world.register_path, by_when="2026-12-01")      # a later sighting set a date again
    for n in range(2, 5):
        pipeline.file_register(led, world, now=LATER + n * (3 * DAY + 60))
    assert len(_kinds(world, "remind")) == 1
    row = acct.get(owed["id"], path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None)


def test_the_live_adapter_finds_a_retired_request_card(tmp_path, monkeypatch):
    from postcall import effects
    from postcall.effects import Effect
    live = effects.Live.__new__(effects.Live)
    seen = []
    monkeypatch.setattr(live, "_db", lambda: str(tmp_path / "approvals.db"))
    monkeypatch.setattr(live, "_ro", lambda path, sql, args: seen.append(sql) or "retired")
    eff = Effect("retire-overdue:apr_synthetic", "retire", {"questionnaire": "apr_synthetic", "reason": "r"})
    assert live.find(eff) == "retire-apr_synthetic"
    assert "approval_requests" in seen[0]


def test_a_card_is_retired_once_whichever_path_asks(led, world, monkeypatch):
    """A retire-event or retire-finished for a card a moot row already asked to retire adds no second retire."""
    pipeline._retire_once(led, "retire-overdue:apr_x", "apr_x", "Its date has passed.")
    pipeline._retire_once(led, "retire-finished:obl_y", "apr_x", "Already done.")
    pipeline._retire_once(led, "retire-event:obl_z", "apr_x", "The meeting time has passed.")
    pipeline._retire_once(led, "retire-event:obl_w", "apr_other", "The meeting time has passed.")
    assert sorted(e["effect_id"] for e in led.effects() if e["kind"] == "retire") == \
        ["retire-event:obl_w", "retire-overdue:apr_x"]


def test_an_unreadable_card_store_never_drops_a_moot_row(led, world, monkeypatch):
    oid, apr = _seen_overdue(led, world, monkeypatch)
    world.answers[apr] = ("missing", None)            # the approvals store could not be read this sweep
    for n in range(1, 3):
        pipeline.file_register(led, world, now=LATER + n * (3 * DAY + 60))
    assert acct.get(oid, path=world.register_path)["status"] == "offered"


def test_an_owed_rows_unapplied_answer_keeps_it_on_its_card_until_applied(led, world, monkeypatch):
    owed = _carded_owed(led, world, monkeypatch)
    world.answers[owed["card_id"]] = ("resumed", 1)      # "Done", tapped mid-sweep: not applied yet
    pipeline.file_register(led, world, now=LATER + 3 * DAY + 60)
    row = acct.get(owed["id"], path=world.register_path)
    assert (row["status"], row["card_id"]) == ("offered", owed["card_id"])


# --- issue #1043 (follow-ups from the #1041 reviews) -----------------------------------------------------

def _sweep(led, world, at):
    """One sweep as its own process: a failed effect is tried once per sweep (Ledger._failed_this_run)."""
    led._failed_this_run.clear()
    pipeline.file_register(led, world, now=at)


def _failing_retires(world, monkeypatch):
    real = world.send

    def send(effect):
        if effect.kind == "retire":
            raise RuntimeError("approval.py retire failed rc=1: busy")
        return real(effect)
    monkeypatch.setattr(world, "send", send)
    return real


def test_a_row_re_offered_on_a_new_card_gets_a_fresh_interval_on_it(led, world, monkeypatch):
    """1. The grace clock is the card's: an old stamp from an earlier card never retires the new one at once."""
    oid, apr = _seen_overdue(led, world, monkeypatch)                  # stamped LATER on the first card
    world.answers[apr] = ("answered", 2)                               # Not now, applied
    pipeline.apply_register_answers(led, world)
    pipeline.file_register(led, world, now=LATER + 600)
    acct._set(oid, world.register_path, status="open", card_id=None)   # reopened by hand: offered again
    at = LATER + 4 * DAY
    pipeline.file_register(led, world, now=at)                          # files the new card
    new = acct.get(oid, path=world.register_path)
    assert new["status"] == "offered" and new["card_id"] not in (None, apr)
    pipeline.file_register(led, world, now=at + 600)
    assert [e for e in _kinds(world, "retire") if e.payload["questionnaire"] == new["card_id"]] == []
    # Its first overdue sighting on the new card (marked after this sweep's sends), not the old card's stamp.
    assert acct.get(oid, path=world.register_path)["last_reminded_at"] == at + 600


def test_a_failed_retire_is_tried_again_after_an_interval_and_the_row_then_drops(led, world, monkeypatch):
    """2. A retire that ended failed never leaves the moot row offered on a live card for good."""
    from postcall import ledger as pledger
    oid, apr = _seen_overdue(led, world, monkeypatch)
    real = _failing_retires(world, monkeypatch)
    at = LATER + 3 * DAY + 60
    for n in range(pledger.MAX_EFFECT_ATTEMPTS + 1):                  # planned, then tried on each later sweep
        _sweep(led, world, at + n * 600)
    assert [e["state"] for e in led.effects() if e["kind"] == "retire"] == ["failed"]
    monkeypatch.setattr(world, "send", real)                           # the card store is back
    _sweep(led, world, at + DAY)                   # inside the interval: held
    assert [e["state"] for e in led.effects() if e["kind"] == "retire"] == ["failed"]
    for n in range(1, 4):
        _sweep(led, world, at + 3 * DAY + 60 + n * 600)
    assert sorted(e["state"] for e in led.effects() if e["kind"] == "retire") == ["confirmed", "failed"]
    assert world.answers[apr] == ("retired", None)
    assert acct.get(oid, path=world.register_path)["status"] == "dropped"


def test_a_card_whose_retires_keep_failing_is_left_for_the_alarm(led, world, monkeypatch):
    """2b. Retries are capped: after RETIRE_TRIES failed retires nothing more is planned (the alarm lists them)."""
    from postcall import ledger as pledger
    oid, apr = _seen_overdue(led, world, monkeypatch)
    _failing_retires(world, monkeypatch)
    t = LATER + 3 * DAY + 60
    for _ in range(pipeline.RETIRE_TRIES + 2):
        for n in range(pledger.MAX_EFFECT_ATTEMPTS + 1):
            _sweep(led, world, t + n * 600)
        t += 3 * DAY + 3600
    states = [e["state"] for e in led.effects() if e["kind"] == "retire"]
    assert states == ["failed"] * pipeline.RETIRE_TRIES
    assert acct.get(oid, path=world.register_path)["status"] == "offered"



def test_an_obsolete_retire_is_planned_again_only_after_an_interval(led, world, monkeypatch):
    """2c. A retire voided unsent (obsolete) counts as a try: planned again one interval later, never at once."""
    import sqlite3 as _sq
    oid, apr = _seen_overdue(led, world, monkeypatch)
    _failing_retires(world, monkeypatch)
    at = LATER + 3 * DAY + 60
    _sweep(led, world, at)
    con = _sq.connect(led.path)
    with con:
        con.execute("UPDATE effects SET state='obsolete' WHERE kind='retire'")
    con.close()
    _sweep(led, world, at + 600)
    assert [e["state"] for e in led.effects() if e["kind"] == "retire"] == ["obsolete"]
    _sweep(led, world, at + 3 * DAY + 60)
    assert sorted(e["effect_id"] for e in led.effects() if e["kind"] == "retire") == \
        [f"retire-overdue:{apr}", f"retire-overdue:{apr}:r2"]

def test_a_dateless_declined_rider_never_holds_the_card_live(led, world, monkeypatch):
    """4. Only an offered rider keeps the card live: a declined one with no date does not, so the moot card retires."""
    oid, apr = _seen_overdue(led, world, monkeypatch)
    rider = acct.record(person="Dana Reyes", what="Send Dana the venue shortlist", direction="promised",
                        source="postcall", source_ref="pocket:rider#5", ts=NOW, similar=False,
                        path=world.register_path)["id"]
    acct._set(rider, world.register_path, status="declined", card_id=apr, by_when=None)
    pipeline.file_register(led, world, now=LATER + 3 * DAY + 60)
    assert [e for e in _kinds(world, "note") if e.payload["obligation"] == oid] == []
    assert [e.payload["questionnaire"] for e in _kinds(world, "retire")] == [apr]


def test_no_still_open_note_lands_on_a_card_that_is_no_longer_pending(led, world, monkeypatch):
    """4b. A note goes only on a pending card; on an answered one the row takes its usual path."""
    offer, apr = _offered(led, world, monkeypatch)
    oid = offer.payload["obligation"]
    rider = acct.record(person="Dana Reyes", what="Send Dana the venue shortlist", direction="promised",
                        source="postcall", source_ref="pocket:rider#6", ts=NOW, similar=False,
                        path=world.register_path)["id"]
    acct._set(rider, world.register_path, status="offered", card_id=apr, by_when=None)
    world.answers[apr] = ("expired", None)
    for n in range(3):
        pipeline.file_register(led, world, now=LATER + n * (3 * DAY + 60))
    assert [e for e in _kinds(world, "note") if e.payload["obligation"] == oid] == []
    assert acct.get(oid, path=world.register_path)["status"] == "dropped"


def test_a_rider_no_postcall_sweep_stamps_starts_its_own_interval_and_then_lets_go(led, world, monkeypatch):
    """5. A rider first seen by another source is stamped here at its first overdue sighting, so it holds the
    card for one interval, never forever."""
    oid, apr = _seen_overdue(led, world, monkeypatch)
    rider = acct.record(person="Dana Reyes", what="Send Dana the venue shortlist", direction="promised",
                        source="message", source_ref="msg:rider-7", ts=NOW, similar=False,
                        path=world.register_path)["id"]
    acct._set(rider, world.register_path, status="offered", card_id=apr, by_when="2026-11-30")
    at = LATER + 3 * DAY + 60
    pipeline.file_register(led, world, now=at)
    assert acct.get(rider, path=world.register_path)["last_reminded_at"] == at
    assert [e for e in _kinds(world, "retire") if e.payload["questionnaire"] == apr] == []
    pipeline.file_register(led, world, now=at + 3 * DAY + 60)
    assert [e.payload["questionnaire"] for e in _kinds(world, "retire")] == [apr]
