"""A recorded call closes the call row it answers (gm GO msg_9d35621a). Fictional names only."""
import json
import os
from datetime import datetime, timezone

import pytest

from accountability import briefs, ledger, persons, recording_close as rc

DAY = 86400
T0 = 1_797_000_000                      # the row is first seen here
PEOPLE = [{"id": "p_kit", "name": "Kit Lomax", "aliases": ["Kit"], "relationship": "client"}]


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    p = str(tmp_path / "acct" / "obligations.db")
    monkeypatch.setenv("ACCOUNTABILITY_DB", p)
    monkeypatch.setenv("OWNER_TZ", "America/New_York")
    monkeypatch.setenv("OWNER_NAMES", "Pat Owner,Pat")
    persons.reset_cache()
    yield p
    persons.reset_cache()


def rec(tmp_path, slug, ts, speakers, lines=None):
    lines = lines or ["Good morning."] * len(speakers)
    d = tmp_path / "rec" / slug
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"created_at": datetime.fromtimestamp(ts, timezone.utc)
                                             .strftime("%Y-%m-%dT%H:%M:%SZ")}))
    body = "\n\n".join(f"**{s}** _[00:0{i}]_\n{ln}" for i, (s, ln) in enumerate(zip(speakers, lines)))
    (d / "transcript.md").write_text(f"# {slug}\n\n## Summary\n\nx\n\n## Transcript\n\n{body}\n")
    return str(tmp_path / "rec")


def row(what, person="Kit Lomax", ref="wa:1", direction="promised"):
    return ledger.record(person=person, what=what, direction=direction, source="intake:whatsapp",
                         source_ref=ref, ts=T0, now=T0, similar=False)["id"]


def jev(yes):
    asked = []

    def decide(state, qs):
        asked.append(state)
        return {"answers": {"discussed": {"noul": 0.9 if yes else 0.2}}}
    decide.asked = asked
    return decide


def test_call_row_and_topic_rules():
    assert rc.is_call_row("Call Kit back to discuss strategy")
    assert rc.is_call_row("Get on a call with Kit to agree on payments")
    assert rc.is_call_row("Catch up with Kit, tomorrow or whenever suits")
    assert not rc.is_call_row("Send Kit the deck")
    assert not rc.is_topic("Call Kit back when you're free")
    assert not rc.is_topic("Call Kit right before the 10:00 session starts")
    assert rc.is_topic("Call Kit about the outstanding documents")
    assert rc.is_topic("Get on a call with Kit to agree on payments")


def test_bare_call_back_closes_on_a_later_recording(db, tmp_path):
    oid = row("Call Kit back when you're free")
    root = rec(tmp_path, "2026-12-28-call", T0 + DAY, ["Pat Owner", "Kit Lomax"])
    d = jev(True)
    out = rc.run(d, root=root, path=db, apply=True)
    assert out["closed_bare"] == 1 and d.asked == []           # no Jev needed for a bare call-back
    assert ledger.get(oid, db)["status"] == "done"
    ev = ledger.evidence(oid, db)[-1]
    day = datetime.fromtimestamp(T0 + DAY, __import__("zoneinfo").ZoneInfo("America/New_York"))
    assert ev["source"] == "postcall:recording" and "2026-12-28-call" in ev["source_ref"]
    assert ev["label"] == f"Call with Kit ({day.strftime('%b')} {day.day})"      # owner copy, never a path
    assert "/" not in ev["label"] and "recordings" not in ev["label"]


def test_recording_before_the_row_or_first_name_only_never_closes(db, tmp_path):
    early = row("Call Kit back", ref="wa:1")
    bare = row("Call Kit back", person="Kit", ref="wa:2")
    root = rec(tmp_path, "before", T0 - DAY, ["Pat Owner", "Kit Lomax"])
    rec(tmp_path, "after", T0 + DAY, ["Pat Owner", "Kit"])           # only a first name diarized
    out = rc.run(jev(True), root=root, path=db, apply=True)
    assert out["candidates"] == 0
    assert ledger.get(early, db)["status"] == "open" and ledger.get(bare, db)["status"] == "open"


def test_topic_row_closes_only_on_jev_yes_with_the_quote(db, tmp_path):
    oid = row("Call Kit about the outstanding documents")
    root = rec(tmp_path, "docs-call", T0 + DAY, ["Pat Owner", "Kit Lomax"],
               ["Hi Kit.", "I will send the outstanding documents tonight."])
    out = rc.run(jev(True), root=root, path=db, apply=True)
    assert out["closed_topic"] == 1
    assert ledger.get(oid, db)["status"] == "done"
    assert "outstanding documents" in ledger.evidence(oid, db)[-1]["excerpt"]


def test_unproven_topic_stays_open_and_the_brief_says_you_spoke(db, tmp_path):
    oid = row("Call Kit about the outstanding documents")
    root = rec(tmp_path, "other-call", T0 + DAY, ["Pat Owner", "Kit Lomax"], ["Hi.", "About the weekend."])
    out = rc.run(jev(False), root=root, path=db, apply=True)
    assert out["unproven"] == 1
    r = ledger.get(oid, db)
    assert r["status"] == "open" and r["card_id"] is None            # no close, no card
    briefs.refresh(T0 + 2 * DAY, db, people=PEOPLE, ics="", force=True)
    b = briefs.get("kit lomax", db)
    ctx = [i["context"] for i in b["only_you"] + b["jobs"] if i.get("context")]
    day = datetime.fromtimestamp(T0 + DAY, __import__("zoneinfo").ZoneInfo("America/New_York"))
    assert ctx == [f"you spoke with Kit on {day.strftime('%b')} {day.day}"]


def test_checked_once_per_recording_then_again_on_a_newer_one(db, tmp_path):
    oid = row("Call Kit about the outstanding documents")
    root = rec(tmp_path, "first", T0 + DAY, ["Pat Owner", "Kit Lomax"])
    no = jev(False)
    rc.run(no, root=root, path=db, apply=True)
    rc.run(no, root=root, path=db, apply=True)
    assert len(no.asked) == 1                                          # not re-asked for the same recording
    rec(tmp_path, "second", T0 + 3 * DAY, ["Pat Owner", "Kit Lomax"], ["Hi.", "The outstanding documents."])
    yes = jev(True)
    out = rc.run(yes, root=root, path=db, apply=True)
    assert len(yes.asked) == 1 and out["closed_topic"] == 1            # the newer call proves it
    assert ledger.get(oid, db)["status"] == "done"


def test_bold_names_outside_the_transcript_are_not_speakers(tmp_path):
    d = tmp_path / "rec" / "summary-bold"
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"created_at": "2026-12-20T15:00:00Z"}))
    (d / "transcript.md").write_text("# x\n\n## Summary\n\n**Kit Lomax** was mentioned.\n\n## Transcript\n\n"
                                     "**Pat Owner** _[00:00]_\nHi.\n\n**Dana Reyes** _[00:04]_\nHello.\n")
    assert rc.recordings(str(tmp_path / "rec"))[0]["speakers"] == {"pat owner", "dana reyes"}


def test_the_owners_own_row_never_matches(db, tmp_path):
    oid = row("Call Pat Owner back", person="Pat Owner")
    root = rec(tmp_path, "any", T0 + DAY, ["Pat Owner", "Kit Lomax"])
    assert rc.run(jev(True), root=root, path=db, apply=True)["candidates"] == 0
    assert ledger.get(oid, db)["status"] == "open"


def test_a_row_closed_meanwhile_is_never_replaced_by_a_new_row(db, tmp_path, monkeypatch):
    oid = row("Call Kit back")
    root = rec(tmp_path, "race", T0 + DAY, ["Pat Owner", "Kit Lomax"])
    real = rc.candidates

    def stale(recs, path=None):
        out = real(recs, path)
        ledger.mark_done(oid, db)                                       # closed elsewhere after the read
        return out
    monkeypatch.setattr(rc, "candidates", stale)
    before = ledger.connect(db).execute("SELECT COUNT(*) FROM obligations").fetchone()[0]
    out = rc.run(jev(True), root=root, path=db, apply=True)
    after = ledger.connect(db).execute("SELECT COUNT(*) FROM obligations").fetchone()[0]
    assert after == before and out["closed_bare"] == 0 and out.get("skipped_moved") == 1


def test_dry_run_writes_nothing(db, tmp_path):
    oid = row("Call Kit back")
    root = rec(tmp_path, "dry", T0 + DAY, ["Pat Owner", "Kit Lomax"])
    out = rc.run(jev(True), root=root, path=db, apply=False)
    assert out["closed_bare"] == 1 and out["rows"][0]["id"] == oid
    assert ledger.get(oid, db)["status"] == "open"
    assert rc.spoke_lines(db) == {}


def test_unknown_speakers_are_not_names(tmp_path):
    root = rec(tmp_path, "u", T0, ["Unknown Speaker 1", "SPEAKER_02", "Kit Lomax"], ["a", "b", "c"])
    assert rc.recordings(root)[0]["speakers"] == {"kit lomax"}


def test_odd_jev_answer_is_unproven_not_an_error(db, tmp_path):
    oid = row("Call Kit about the contract")
    root = rec(tmp_path, "odd", T0 + DAY, ["Pat Owner", "Kit Lomax"])
    out = rc.run(lambda s, q: {"answers": {"discussed": "yes"}}, root=root, path=db, apply=True)
    assert out["unproven"] == 1 and out["errors"] == 0
    assert ledger.get(oid, db)["status"] == "open"


def test_an_empty_evidence_label_never_reaches_the_brief(db):
    oid = row("Send Kit the deck")
    con = ledger.connect(db)
    with con:
        con.execute("INSERT INTO evidence (obligation_id, source, source_ref, ts, label, excerpt, added_at)"
                    " VALUES (?, 'due', 'due:1', ?, '', '', ?)", (oid, T0 + 60, T0 + 60))
    con.close()
    briefs.refresh(T0 + DAY, db, people=PEOPLE, ics="", force=True)
    labels = [e["label"] for e in briefs.get("kit lomax", db)["recent"]]
    assert "" not in labels and "due date updated" in labels


def test_a_parked_person_leaves_the_tray_and_the_pick_but_keeps_the_brief(db):
    from accountability import stakes
    a = row("Send Kit the deck", ref="wa:1")
    b = row("Send Dana the plan", person="Dana Reyes", ref="wa:2")
    for oid in (a, b):
        stakes.put(oid, db, T0, relationship="client", due_at=T0 + 3600, due_source="named_date")
    con = stakes.connect(db)
    with con:
        con.execute("UPDATE stakes SET priority=-10 WHERE obligation_id=?", (a,))
    con.close()
    feed = {r["id"]: r for r in stakes.tray_feed(T0, db, horizon="all")}
    assert feed[a]["lane"] == "parked" and feed[b]["lane"] == "yours"
    assert a not in {r["id"] for r in stakes.tray_feed(T0, db)}          # out of today's Now feed
    assert stakes.pick_top_today(T0, db) == [b]
    briefs.refresh(T0, db, people=PEOPLE + [{"id": "p_dana", "name": "Dana Reyes", "aliases": []}], ics="", force=True)
    assert briefs.get("kit lomax", db) is not None                       # still reachable by name


def test_a_company_after_the_owner_name_is_not_a_surname():
    from accountability import wording
    assert wording.second_person("Show Pat RunDay's integration") == "Show you RunDay's integration"
    assert wording.second_person("Pat Lomax sends it") == "Pat Lomax sends it"


def test_no_owner_names_fails_closed(db, tmp_path, monkeypatch):
    row("Call Kit back")
    root = rec(tmp_path, "any", T0 + DAY, ["Pat Owner", "Kit Lomax"])
    monkeypatch.delenv("OWNER_NAMES")
    assert rc.run(jev(True), root=root, path=db, apply=True)["candidates"] == 0
