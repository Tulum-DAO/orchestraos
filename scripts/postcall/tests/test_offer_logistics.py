"""Meeting logistics are recorded on the register but never offered: a card asking "want an agent to
draft a calendar invite ..." should not exist. Real work that only mentions a meeting is still
offered. All data is synthetic."""
import pytest

from accountability import ledger as acct
from postcall import effects, ledger, pipeline

from . import _calls

QUOTE = "I'll take care of that before we talk again."


@pytest.fixture(autouse=True)
def register_mode(monkeypatch):
    monkeypatch.setenv("POSTCALL_CARDS", "register")


def _row(tmp_path, monkeypatch, agent_work, text=None):
    world = effects.Recorder()
    world.register_path = str(tmp_path / "register" / "obligations.db")
    led = ledger.Ledger(str(tmp_path / "ledger.db"))
    _calls.verified(monkeypatch)
    call, ex = _calls.call([_calls.item(QUOTE, counterpart="Osman", agent_takeable=True, agent_work=agent_work,
                                        text=text)])
    assert pipeline.process(call, ledger=led, extractor=ex, effects=world).status == "recorded"
    (row,) = acct.open_obligations(path=world.register_path)
    return row


@pytest.mark.parametrize("agent_work,text", [
    ("draft a calendar invite for tomorrow's follow-up with Osman", None),
    ("draft the calendar invite details by Thu", None),
    ("schedule a follow-up call with Osman", None),
    ("reschedule the Thursday call with Osman", None),
    ("move tomorrow's meeting to Friday", None),
    ("duplicate the follow-up meeting for next week", None),
    ("send Osman the Zoom link", None),
    ("book a time with Osman next week", None),
    ("draft a short note to Osman", "Reschedule the demo with Osman"),
])
def test_meeting_logistics_are_recorded_without_an_offer(tmp_path, monkeypatch, agent_work, text):
    row = _row(tmp_path, monkeypatch, agent_work, text)
    assert row["person"] == "Osman" and row["direction"] == "promised"
    assert row["offer"] is None and row["owning_agent"] is None


@pytest.mark.parametrize("agent_work", [
    "prep brief for Thursday's follow-up",
    "draft the onboarding step copy and list of booking links",
    "meeting brief on TruTech",
    "draft the agenda for the next sync",
    "set up a demo account for Osman",
    "set up the follow-up session deck",
    "set up a demo database for Osman",
    "set up demo data for Osman",
    "draft the meeting brief explaining how to schedule a call",
    "draft a call link tracking report for Osman",
])
def test_real_work_that_mentions_a_meeting_is_still_offered(tmp_path, monkeypatch, agent_work):
    row = _row(tmp_path, monkeypatch, agent_work)
    assert row["offer"] and agent_work.split()[0] in row["offer"]
