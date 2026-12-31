"""stakes_extract: Jev answers -> stakes flags; amounts parsed from the text; relationship guessed once."""
import pytest

from accountability import ledger, stakes, stakes_extract as sx


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_TZ", "America/New_York")
    return p


def fake(money=0.9, fyi=0.1, nudge=0.8, blocked="person", rel="prospect"):
    calls = []

    def decide(state, qs):
        calls.append((state, set(qs)))
        a = {"fyi": {"noul": fyi}, "nudge": {"noul": nudge}, "money": {"noul": money},
             "blocked": {"choice": blocked, "confidence": 0.9}}
        if "relationship" in qs:
            a["relationship"] = {"choice": rel, "confidence": 0.9}
        return {"answers": a}
    decide.calls = calls
    return decide


def _row(person="Sam Ortiz", what="send the invoice", excerpt="Can you send the $1,200 invoice? any update?", ref="wa:1"):
    return ledger.record(person=person, what=what, direction="asked", source="intake:whatsapp",
                         source_ref=ref, ts=1_800_000_000, excerpt=excerpt, sender=person)["id"]


def test_amounts_and_currencies():
    assert sx.money_amount("deposit $1,200 then $300") == {"amount": 1200.0, "currency": "USD"}
    assert sx.money_amount("presupuesto 12 mil pesos") == {"amount": 12000.0, "currency": "MXN"}
    assert sx.money_amount("about 500K a year") is None
    assert sx.money_amount("$5k retainer") == {"amount": 5000.0, "currency": "USD"}


def test_run_fills_flags_and_guesses_relationship_once_per_person(db):
    a = _row()
    b = _row(what="share the deck", excerpt="deck please", ref="wa:2")
    d = fake()
    counts = sx.run(d, now=1_800_000_100, people=[])
    assert counts["rows"] == 2 and counts["relationship_guessed"] == 1
    assert sum("relationship" in qs for _, qs in d.calls) == 1
    s = stakes.get(a)
    assert (s["money_amount"], s["money_currency"], s["blocked"], s["nudge"], s["fyi"]) == (1200.0, "USD", "person", 1, 0)
    assert s["extracted_at"] == 1_800_000_100
    assert stakes.relationship_for("Sam Ortiz", "work", [], con=stakes.connect(db))["relationship"] == "prospect"
    assert sx.run(fake(), people=[])["rows"] == 0          # idempotent
    stakes.refresh(1_800_000_200, people=[], ics_text="")
    assert stakes.get(a)["relationship"] == "prospect" and stakes.get(a)["due_source"] == "nudge"


def test_low_confidence_means_no_flag_and_tagged_people_are_not_asked(db):
    a = _row(person="Dana Reyes")
    d = fake(money=0.4, nudge=0.2, blocked="person")
    sx.run(d, people=[{"name": "Dana Reyes", "aliases": [], "relationship": "client"}])
    s = stakes.get(a)
    assert s["money_note"] is None and s["nudge"] == 0
    assert all("relationship" not in qs for _, qs in d.calls)


def test_evidence_reaches_jev_but_is_capped(db):
    _row(excerpt="x" * 5000)
    d = fake()
    sx.run(d, people=[])
    assert len(d.calls[0][0]["evidence"]) <= sx.EXCERPT_CAP + 50


def test_an_amount_never_borrows_a_k_from_the_next_line():
    assert sx.money_amount("rates:\n$3,200\nKia Rio") == {"amount": 3200.0, "currency": "USD"}
    assert sx.money_amount("$2k deposit") == {"amount": 2000.0, "currency": "USD"}
