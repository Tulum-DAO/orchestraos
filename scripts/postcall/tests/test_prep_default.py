"""Prep default (person-briefs step 3, gm msg_d77a7cc1): a job that is internal, reversible and involves no
outside contact gets NO card. It is handed to its owner at once (one dispatch, marked prep-only) and the
person's brief shows it in progress. A card only when the job needs Shaw's judgment, money, voice or
outside contact. The grouping pass is a fake CLI here. All data is synthetic."""
import hashlib
import sqlite3

import pytest

from accountability import ledger as acct
from postcall import pipeline

from .test_offer_groups import (DELIVERABLE, NOW, RHEA, FakeCli, _process, _rows, grouping_on, led,  # noqa: F401
                                world)


@pytest.fixture(autouse=True)
def prep_on(monkeypatch, grouping_on):                       # noqa: F811
    monkeypatch.setenv("POSTCALL_PREP_DEFAULT", "1")


def _job(prep, can=True):
    def reply(new, recent, doc):
        g = {"new": new, "attach_to": "", "deliverable": DELIVERABLE, "intentmagic_data": True, "agent_can_do": can}
        if prep is not None:
            g["prep"] = prep
        return {"groups": [g]}
    return reply


def test_an_internal_prep_job_is_handed_at_once_with_no_card(led, world, monkeypatch):
    FakeCli(monkeypatch, _job(True))
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    pipeline.file_register(led, world, now=NOW + 300)
    assert [e for e in world.sent if e.kind == "offer"] == []
    (d,) = [e for e in world.sent if e.kind == "dispatch"]
    assert d.payload["seat"] == "pm-intentmagic"
    assert d.payload["agent_work"].startswith(DELIVERABLE + " (covers: ")
    assert "do not contact anyone" in d.payload["agent_work"].lower()
    rows = _rows(world)
    assert len(rows) == 4 and {r["status"] for r in rows} == {"handed"} and {r["card_id"] for r in rows} == {None}
    assert {r["owning_agent"] for r in rows} == {"pm-intentmagic"}


@pytest.mark.parametrize("prep", [False, None])
def test_a_job_that_needs_shaw_or_says_nothing_still_gets_its_one_card(led, world, monkeypatch, prep):
    FakeCli(monkeypatch, _job(prep))
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    assert len([e for e in world.sent if e.kind == "offer"]) == 1
    assert [e for e in world.sent if e.kind == "dispatch"] == []


def test_off_without_the_flag_a_prep_job_still_gets_its_card(led, world, monkeypatch):
    monkeypatch.delenv("POSTCALL_PREP_DEFAULT")
    FakeCli(monkeypatch, _job(True))
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    assert len([e for e in world.sent if e.kind == "offer"]) == 1
    assert [e for e in world.sent if e.kind == "dispatch"] == []


def _brief_columns(world):
    """What intake-dev's briefs.connect() adds to the register (PR #1024)."""
    acct.open_obligations(path=world.register_path)          # creates the schema
    con = sqlite3.connect(world.register_path)
    with con:
        con.execute("ALTER TABLE obligations ADD COLUMN job_id TEXT")
        con.execute("ALTER TABLE obligations ADD COLUMN job_deliverable TEXT")
        con.execute("CREATE TABLE person_row_class (obligation_id TEXT PRIMARY KEY, only_you INTEGER NOT NULL,"
                    " source TEXT NOT NULL, at INTEGER NOT NULL)")
    con.close()


def _job_cols(world):
    con = sqlite3.connect(world.register_path)
    try:
        return {r[0]: (r[1], r[2]) for r in con.execute("SELECT id, job_id, job_deliverable FROM obligations")}
    finally:
        con.close()


@pytest.mark.parametrize("prep", [True, False])
def test_a_group_writes_one_job_id_on_every_row_and_the_deliverable_on_the_lead(led, world, monkeypatch, prep):
    _brief_columns(world)
    FakeCli(monkeypatch, _job(prep))
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    cols = _job_cols(world)
    lead = min(pipeline._load_groups().items(), key=lambda kv: "lead" not in kv[1])[0]
    want = "job_" + hashlib.sha1(f"{acct.person_key('Rhea Vance')}|{lead}".encode()).hexdigest()[:12]
    assert {j for j, _ in cols.values()} == {want}
    assert cols[lead][1] == DELIVERABLE and {d for i, (_, d) in cols.items() if i != lead} == {None}


def test_a_promise_only_shaw_can_keep_is_classed_only_you(led, world, monkeypatch):
    _brief_columns(world)
    FakeCli(monkeypatch, _job(None, can=False))
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    (row,) = _rows(world)
    con = sqlite3.connect(world.register_path)
    try:
        assert con.execute("SELECT only_you, source FROM person_row_class WHERE obligation_id=?",
                           (row["id"],)).fetchone() == (1, "postcall")
    finally:
        con.close()


def test_without_the_brief_columns_grouping_still_works(led, world, monkeypatch):
    FakeCli(monkeypatch, _job(False))
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    assert len([e for e in world.sent if e.kind == "offer"]) == 1


def test_a_crash_before_the_dispatch_is_finished_next_sweep_even_with_the_flag_off(led, world, monkeypatch):
    """codex prep r1: the rows are handed in one transaction; a crash before the dispatch is recovered on the
    next sweep whatever the flags say then: one dispatch, never a card."""
    FakeCli(monkeypatch, _job(True))
    _process(led, world, RHEA, monkeypatch)
    real = led._decide
    monkeypatch.setattr(led, "_decide", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        pipeline.file_register(led, world, now=NOW)
    assert {r["status"] for r in _rows(world)} == {"handed"}          # every row or none, never half
    monkeypatch.setattr(led, "_decide", real)
    monkeypatch.delenv("POSTCALL_PREP_DEFAULT")
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    pipeline.file_register(led, world, now=NOW + 300)
    pipeline.file_register(led, world, now=NOW + 600)
    assert [e for e in world.sent if e.kind == "offer"] == []
    assert len([e for e in world.sent if e.kind == "dispatch"]) == 1


def test_a_row_changed_during_the_pass_is_never_handed_or_dispatched(led, world, monkeypatch):
    _process(led, world, RHEA[:2], monkeypatch)
    member = _rows(world)[1]["id"]

    def reply(new, recent, doc):
        acct._set(member, world.register_path, what="Something else entirely")   # another writer, mid-pass
        return _job(True)(new, recent, doc)

    FakeCli(monkeypatch, reply)
    pipeline.file_register(led, world, now=NOW)
    assert {r["status"] for r in _rows(world)} == {"open"}
    assert [e for e in world.sent if e.kind in ("dispatch", "offer")] == [] and pipeline._load_groups() == {}


def test_a_row_with_an_offer_already_on_its_way_keeps_its_card(led, world, monkeypatch):
    from postcall import effects
    _process(led, world, RHEA[:1], monkeypatch)
    lead = _rows(world)[0]["id"]
    led.plan(effects.Effect(f"offer:{lead}", "offer", {"question": "q", "summary": "s", "options": ["Yes", "Not now"],
                                                      "obligation": lead}), call_id=None)
    FakeCli(monkeypatch, _job(True))
    pipeline.file_register(led, world, now=NOW)
    assert [e for e in world.sent if e.kind == "dispatch"] == []
    assert len([e for e in world.sent if e.kind == "offer"]) == 1


@pytest.mark.parametrize("as_member,state", [(True, "planned"), (False, "failed"), (False, "sent")])
def test_any_offer_that_may_have_reached_shaw_rules_out_prep(led, world, monkeypatch, as_member, state):
    """codex prep r2: a failed or sent offer may have been delivered; a row riding on another offer counts too."""
    from postcall import effects
    _process(led, world, RHEA[:1], monkeypatch)
    row = _rows(world)[0]["id"]
    payload = {"question": "q", "summary": "s", "options": ["Yes", "Not now"],
               **({"obligation": "obl_other", "members": [row]} if as_member else {"obligation": row})}
    led.plan(effects.Effect("offer:old", "offer", payload), call_id=None)
    con = sqlite3.connect(led.path)
    with con:
        con.execute("UPDATE effects SET state=? WHERE effect_id='offer:old'", (state,))
    con.close()
    FakeCli(monkeypatch, _job(True))
    pipeline.file_register(led, world, now=NOW)
    assert [e for e in world.sent if e.kind == "dispatch"] == []
    assert _rows(world)[0]["status"] != "handed"


def test_a_claim_whose_rows_changed_before_the_dispatch_gives_its_rows_back(led, world, monkeypatch):
    FakeCli(monkeypatch, _job(True))
    _process(led, world, RHEA[:2], monkeypatch)
    real = led._decide
    monkeypatch.setattr(led, "_decide", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        pipeline.file_register(led, world, now=NOW)
    monkeypatch.setattr(led, "_decide", real)
    member = _rows(world)[1]["id"]
    acct._set(member, world.register_path, what="Plan the spring offsite")           # changed meanwhile
    cli = FakeCli(monkeypatch, lambda new, recent, doc: {"groups": [{"new": new, "deliverable": "Plan the offsite",
                                                                      "agent_can_do": True, "prep": False}]})
    pipeline.file_register(led, world, now=NOW + 300)
    assert [e for e in world.sent if e.kind == "dispatch"] == []         # the old claim never goes out
    assert cli.calls == 1 and sorted(cli.prompts[0].count(i) > 0 for i in (member,)) == [True]   # decided again
    assert len([e for e in world.sent if e.kind == "offer"]) == 1     # ...as what the rows say now


def test_recovery_dispatches_the_frozen_commitment_without_choosing_again(led, world, monkeypatch):
    """codex prep r2: the claim freezes the key; a retry never re-selects (it could pick another item)."""
    FakeCli(monkeypatch, _job(True))
    _process(led, world, RHEA, monkeypatch)
    real = led._decide
    monkeypatch.setattr(led, "_decide", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        pipeline.file_register(led, world, now=NOW)
    monkeypatch.setattr(led, "_decide", real)
    monkeypatch.setattr(pipeline, "_offer_dispatch", lambda *a, **k: (_ for _ in ()).throw(AssertionError("re-chose")))
    pipeline.file_register(led, world, now=NOW + 300)
    assert len([e for e in world.sent if e.kind == "dispatch"]) == 1


def test_prep_needs_an_explicit_agent_can_do_too():
    from postcall import offer_groups
    rows = [{"id": "a", "person": "Rhea Vance", "person_key": "rhea vance", "what": "x"}]
    for can in (None, "false", "true", 1):
        (g,) = offer_groups.validate({"groups": [{"new": ["a"], "deliverable": "Job", "agent_can_do": can,
                                                  "prep": True}]}, rows, [])
        assert g.prep is False
    (g,) = offer_groups.validate({"groups": [{"new": ["a"], "deliverable": "Job", "agent_can_do": True,
                                              "prep": True}]}, rows, [])
    assert g.prep is True


def _crash_before_decide(led, world, monkeypatch, rows=RHEA[:2]):
    FakeCli(monkeypatch, _job(True))
    _process(led, world, rows, monkeypatch)
    real = led._decide
    monkeypatch.setattr(led, "_decide", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        pipeline.file_register(led, world, now=NOW)
    monkeypatch.setattr(led, "_decide", real)


def test_a_claim_is_forgotten_only_when_every_row_is_still_open(led, world, monkeypatch):
    """codex prep r3: reopening the lead alone must not hide members that were handed with nothing sent."""
    _crash_before_decide(led, world, monkeypatch)
    lead = next(k for k, v in pipeline._load_groups().items() if v.get("lead") == k)
    acct._set(lead, world.register_path, status="open")
    FakeCli(monkeypatch, lambda new, recent, doc: {"groups": [{"new": new, "deliverable": DELIVERABLE,
                                                              "agent_can_do": True, "prep": False}]})
    pipeline.file_register(led, world, now=NOW + 300)
    assert [e for e in world.sent if e.kind == "dispatch"] == []
    assert {r["status"] for r in _rows(world)} == {"offered"}          # members given back too, one card


def test_a_dispatch_decided_before_the_crash_is_not_reported_as_unsent(led, world, monkeypatch):
    FakeCli(monkeypatch, _job(True))
    _process(led, world, RHEA[:2], monkeypatch)
    real_save = pipeline._save_groups

    def save(data):
        if any((v or {}).get("prep") == "dispatched" for v in data.values()):
            raise RuntimeError("crash after the decision")
        real_save(data)

    monkeypatch.setattr(pipeline, "_save_groups", save)
    with pytest.raises(RuntimeError):
        pipeline.file_register(led, world, now=NOW)
    monkeypatch.setattr(pipeline, "_save_groups", real_save)
    member = _rows(world)[1]["id"]
    acct._set(member, world.register_path, what="Plan the spring offsite")
    pipeline.file_register(led, world, now=NOW + 300)
    assert len([e for e in world.sent if e.kind == "dispatch"]) == 1
    assert [e for e in world.sent if e.kind == "notice" and "not dispatched" in e.payload["subject"]] == []


def test_a_row_re_handed_elsewhere_during_a_crash_is_left_there_and_gm_is_told(led, world, monkeypatch):
    """codex prep r5: never a row left handed with nothing sent and nobody told."""
    _crash_before_decide(led, world, monkeypatch)
    member = _rows(world)[1]["id"]
    acct._set(member, world.register_path, owning_agent="pm-glenn")          # re-handed by someone else
    FakeCli(monkeypatch, lambda new, recent, doc: {"groups": [{"new": new, "deliverable": DELIVERABLE,
                                                              "agent_can_do": True, "prep": False}]})
    pipeline.file_register(led, world, now=NOW + 300)
    assert [e for e in world.sent if e.kind == "dispatch"] == []
    assert acct.get(member, path=world.register_path)["owning_agent"] == "pm-glenn"
    notes = [e for e in world.sent if e.kind == "notice" and e.payload["to"] == "gm"]
    assert len(notes) == 1 and member in notes[0].payload["body"]
