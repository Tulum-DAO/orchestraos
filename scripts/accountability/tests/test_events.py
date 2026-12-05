"""Meeting rows are events: they are not reminded, and a passed meeting is closed.

All names and times are synthetic."""
import subprocess
import sys

from accountability import ledger
from accountability.backfill_events import apply_flags, matching


WHEN = "2026-12-05 15:00"

EVENTS = [
    "Attend the 60-minute Google Meet with Dana at 3 PM Eastern today",
    "Join Dana on the Google Meet call",
    "Meet Dana to work on integrating signals into the app",
    "Attend the brotherhood circle at Dana's house, 6pm",
]
WORK = [
    "Call Dana today about possible business",
    "Schedule and join an urgent call with Dana",
    "Reply to Dana and arrange a call",
    "Confirm the postponed call time with Dana",
    "Dana to book a group call with Lee and Shaw",
    "Reply about meeting on the product, even briefly",
    "Meet the Friday deadline for the proposal",
    "Meet the quota by month end",
]


def test_the_classifier_table():
    for what in EVENTS:
        assert ledger.is_event(what, WHEN), what
        assert ledger.is_event(what, None) is False
    for what in WORK:
        assert ledger.is_event(what, WHEN) is False, what
    assert ledger.is_event("Be at the office for the review", WHEN)
    assert ledger.is_event("Go to the afternoon session", WHEN)
    assert ledger.is_event("Shaw to attend the afternoon session", WHEN)
    assert ledger.is_event("Set up the room before the session", WHEN) is False


def _offered(path, what, by_when, event, source_ref):
    row = ledger.record(person="Dana Reyes", what=what, direction="promised", source="postcall",
                        source_ref=source_ref, by_when=by_when, offer="want an agent to go?",
                        owning_agent="gm", event=event, path=path)
    ledger.mark_offered(row["id"], "apr_" + source_ref, path=path)
    return row["id"]


def test_a_passed_event_is_not_reminded_and_the_same_work_row_is(tmp_path):
    path = str(tmp_path / "obligations.db")
    event = _offered(path, "Attend the review with Dana", "2020-01-01", True, "e1")
    work = _offered(path, "Send Dana the notes", "2020-01-01", False, "w1")
    due = {r["id"] for r in ledger.reminders_due(path=path)}
    assert event not in due
    assert work in due


def test_an_open_event_with_no_card_closes_when_its_time_passes(tmp_path):
    path = str(tmp_path / "obligations.db")
    open_id = ledger.record(person="Dana Reyes", what="Attend the review with Dana", direction="promised",
                            source="postcall", source_ref="open-e", by_when="2020-01-01", event=True,
                            path=path)["id"]
    handed = ledger.record(person="Dana Reyes", what="Join Dana on the call", direction="promised",
                           source="postcall", source_ref="hand-e", by_when="2020-01-01", event=True,
                           path=path)["id"]
    ledger.mark_handed(handed, path=path)
    closed = {r["id"] for r in ledger.close_passed_events(path=path)}
    assert closed == {open_id}
    assert ledger.get(open_id, path=path)["status"] == "done"
    assert ledger.get(handed, path=path)["status"] == "handed"


def test_a_deadline_added_later_flags_the_row(tmp_path):
    path = str(tmp_path / "obligations.db")
    row = ledger.record(person="Dana Reyes", what="Attend the review with Dana", direction="promised",
                        source="postcall", source_ref="late-1", path=path)
    assert ledger.get(row["id"], path=path)["event"] == 0
    assert ledger.update_due(row["id"], "2026-12-20", path=path)
    assert ledger.get(row["id"], path=path)["event"] == 1


def test_close_passed_events_marks_only_a_passed_event(tmp_path):
    path = str(tmp_path / "obligations.db")
    # 2026-06-15 12:00 UTC.
    now = 1781524800
    tz = "UTC"
    passed = _offered(path, "Attend the review with Dana", "2026-06-15 11:00", True, "past-dt")
    future = _offered(path, "Join Dana on the call", "2026-06-15 13:00", True, "future-dt")
    today = _offered(path, "Meet Dana about the plan", "2026-06-15", True, "today-date")
    yesterday = _offered(path, "Attend the morning session", "2026-06-14", True, "yest-date")
    work = _offered(path, "Send Dana the notes", "2026-06-14", False, "work-date")
    closed = {r["id"] for r in ledger.close_passed_events(now, tz, path)}
    assert closed == {passed, yesterday}
    assert ledger.get(passed, path=path)["status"] == "done"
    assert ledger.get(yesterday, path=path)["status"] == "done"
    assert ledger.get(future, path=path)["status"] == "offered"
    assert ledger.get(today, path=path)["status"] == "offered"
    assert ledger.get(work, path=path)["status"] == "offered"


def test_backfill_dry_run_writes_nothing_and_apply_flags_only_events(tmp_path):
    path = str(tmp_path / "obligations.db")
    event = ledger.record(person="Dana Reyes", what="Attend the review with Dana", direction="promised",
                          source="postcall", source_ref="b1", by_when=WHEN, path=path)["id"]
    work = ledger.record(person="Dana Reyes", what="Send Dana the notes", direction="promised",
                         source="postcall", source_ref="b2", by_when=WHEN, path=path)["id"]
    script = "scripts/accountability/backfill_events.py"
    dry = subprocess.run([sys.executable, script, "--db", path], capture_output=True, text=True, check=True)
    assert "count 1" in dry.stdout
    assert event in dry.stdout and work not in dry.stdout
    assert ledger.get(event, path=path)["event"] == 0
    assert apply_flags(path) == 1
    assert ledger.get(event, path=path)["event"] == 1
    assert ledger.get(work, path=path)["event"] == 0
    assert [r["id"] for r in matching(path)] == [event]
    again = subprocess.run([sys.executable, script, "--db", path, "--apply"],
                           capture_output=True, text=True, check=True)
    assert "count 1" in again.stdout
    assert ledger.get(event, path=path)["event"] == 1
