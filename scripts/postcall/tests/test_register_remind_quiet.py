"""An overdue row never re-pushes, retitles or files a second card (gm msg_cfa1b79f, as intake 3d40fed4).

A row on a card that other live rows still ride on gets one "Still open: <what>" note on that card (no
retitle, no notify). An offer he never took is moot once its date passes: the card retires quietly and the
row drops. A declined row is his own move: an only-you tracking line on the person's brief, and its card
retires if it is still pending. An owed row keeps its one first reminder card; at its next reminder that card
retires quietly and the row becomes a tracking line ("they owe you" on the person's brief: open, no card, no
by-when). All data is synthetic."""
import sqlite3

from accountability import ledger as acct
from postcall import pipeline

from .test_register_repush import DAY, LATER, clock  # noqa: F401
from .test_register_switch import NOW, _offered, _process, _two_items, led, register_mode, world  # noqa: F401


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
    assert _kinds(world, "retire") == [] and _kinds(world, "repush") == []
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
    _process(led, world, _two_items(), monkeypatch)
    pipeline.file_register(led, world, now=LATER)
    owed = _row(world, "owed")
    (rem,) = [e for e in _kinds(world, "remind") if e.payload["obligation"] == owed["id"]]
    card = world.find(rem)
    assert owed["card_id"] == card
    for n in range(1, 5):
        pipeline.file_register(led, world, now=LATER + n * (3 * DAY + 60))
    assert _kinds(world, "repush") == []
    assert len(_kinds(world, "remind")) == 1                    # never a second reminder card
    (ret,) = [e for e in _kinds(world, "retire") if e.payload["questionnaire"] == card]
    assert ret.payload["reason"] == "Tracked on the person's brief."
    row = acct.get(owed["id"], path=world.register_path)
    assert (row["status"], row["card_id"], row["by_when"]) == ("open", None, None)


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
