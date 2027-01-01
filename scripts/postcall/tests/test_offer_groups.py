"""One offer per real deliverable (gm msg_9041d3bd): promises to one person that are parts of one job get
ONE card naming the whole job and its owner; a restatement of recent work gets no card; a promise only
the owner can keep gets no offer. The grouping pass is a fake CLI here. All data is synthetic."""
import json
import os
import subprocess

import pytest

from accountability import ledger as acct
from postcall import effects, ledger, offer_groups, pipeline

from . import _calls

NOW = 1796200000    # 2026-12-02, mid-morning local: outside quiet hours
WHO = "Rhea Vance"
PULL = "I'll pull the intent lists and filter for founders and CEOs."
RANK = "Then I'll send you the top people most worth your time."
TRIAL = "You can have a month of the data for free to test it."
LEADS = "I'll put together lead lists of people looking for catering."
PAY = "I'll pay you back the seven fifty this week."
DELIVERABLE = "Build Rhea's free-trial lead pack: catering buyers, founders and CEOs, ranked top prospects"


class World(effects.Recorder):
    def __init__(self, register):
        super().__init__()
        self.register_path = register
        self.answers = {}

    def request_answer(self, external_id):
        return self.answers.get(external_id, ("pending", None))


@pytest.fixture(autouse=True)
def grouping_on(monkeypatch, tmp_path):
    monkeypatch.setenv("POSTCALL_CARDS", "register")
    monkeypatch.setenv("POSTCALL_OFFER_GROUPS", "1")
    reg = tmp_path / "registry" / "registry.json"
    reg.parent.mkdir()
    reg.write_text(json.dumps({"agents": {"pm-intentmagic": {"status": "online"}}}))
    monkeypatch.setenv("POSTCALL_REGISTRY_FILE", str(reg))


@pytest.fixture
def world(tmp_path):
    return World(str(tmp_path / "register" / "obligations.db"))


@pytest.fixture
def led(tmp_path):
    return ledger.Ledger(str(tmp_path / "ledger.db"))


class FakeCli:
    """Stands in for `claude -p`: answers with `reply(new_ids, recent_ids)` and counts the runs."""

    def __init__(self, monkeypatch, reply):
        self.calls, self.reply, self.prompts = 0, reply, []
        monkeypatch.setattr(offer_groups.subprocess, "run", self)

    def __call__(self, argv, **kw):
        self.calls += 1
        self.prompts.append(kw["input"])
        doc = json.loads(kw["input"].split("PROMISES:\n", 1)[1])
        out = self.reply([r["id"] for r in doc["new"]], [r["id"] for r in doc["recent"]], doc)
        if out is None:
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")


def _item(quote, work, **kw):
    return _calls.item(quote, counterpart=WHO, agent_takeable=True, agent_work=work, **kw)


RHEA = [_item(PULL, "pull the intent lists filtered to founder and CEO titles", deliverable="intent lists",
               text="Pull the intent lists and filter for founders and CEOs"),
         _item(RANK, "draft a ranked top-prospects shortlist", deliverable="shortlist",
               text="Send Rhea the top people most worth his time"),
         _item(TRIAL, "draft an internal note defining the free trial scope", deliverable="trial note",
               text="Give Rhea a month of intent data free to test"),
         _item(LEADS, "draft a prospect lead list of catering buyers", deliverable="lead list",
               text="Put together catering lead lists for Rhea")]
RESTATED = _item("Like I said, I'll get you those catering buyer lists.", "draft a lead list",
                 deliverable="buyer lists", text="Get Rhea the catering buyer lists")


def _process(led, world, items, monkeypatch, **kw):
    _calls.verified(monkeypatch)
    call, ex = _calls.call(items, **kw)
    return pipeline.process(call, ledger=led, extractor=ex, effects=world)


def _rows(world):
    return acct.open_obligations(path=world.register_path)


def _one_job(new, recent, doc):
    return {"groups": [{"new": new, "attach_to": "", "deliverable": DELIVERABLE,
                        "ready_by": "before your next call with Rhea", "intentmagic_data": True,
                        "agent_can_do": True}]}


def test_four_parts_of_one_job_get_one_card_naming_the_job_and_its_owner(led, world, monkeypatch):
    cli = FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    offers = [e for e in world.sent if e.kind == "offer"]
    assert len(offers) == 1 and cli.calls == 1
    q, body = offers[0].payload["question"], offers[0].payload["summary"]
    assert q == f"{WHO}: want pm-intentmagic to {DELIVERABLE[:1].lower() + DELIVERABLE[1:]} before your next call with Rhea?"
    assert "Yes hands it to pm-intentmagic" in body and "hands it to gm" not in body
    rows = _rows(world)
    assert len(rows) == 4
    for r in rows:                                           # each promise listed once on the one card
        assert body.count(f"- {r['what']}") == 1
    card = world.find(offers[0])
    assert {r["status"] for r in _rows(world)} == {"offered"} and {r["card_id"] for r in _rows(world)} == {card}


def test_yes_hands_the_whole_job_once_and_every_promise_on_the_card(led, world, monkeypatch):
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    offer = next(e for e in world.sent if e.kind == "offer")
    world.answers[world.find(offer)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    pipeline.apply_register_answers(led, world)
    dispatches = [e for e in world.sent if e.kind == "dispatch"]
    assert len(dispatches) == 1
    assert dispatches[0].payload["seat"] == "pm-intentmagic"
    assert dispatches[0].payload["agent_work"].startswith(DELIVERABLE + " (covers: ")
    rows = {r["id"]: r for r in _rows(world)}
    assert {r["status"] for r in rows.values()} == {"handed"}
    assert {r["owning_agent"] for r in rows.values()} == {"pm-intentmagic"}


def test_not_now_declines_every_promise_on_the_card(led, world, monkeypatch):
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    offer = next(e for e in world.sent if e.kind == "offer")
    world.answers[world.find(offer)] = ("resumed", 2)
    pipeline.apply_register_answers(led, world)
    pipeline.file_register(led, world, now=NOW)
    assert {r["status"] for r in _rows(world)} == {"declined"}
    assert [e.kind for e in world.sent].count("offer") == 1


def test_a_promise_only_the_owner_can_keep_gets_no_offer(led, world, monkeypatch):
    cli = FakeCli(monkeypatch, lambda new, recent, doc: {"groups": [
        {"new": new, "deliverable": "Pay Rhea back", "agent_can_do": False}]})
    _process(led, world, [_item(PAY, "draft a payment reminder", text="Pay Rhea back the seven fifty")], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    pipeline.file_register(led, world, now=NOW)
    assert [e for e in world.sent if e.kind == "offer"] == [] and cli.calls == 1
    (row,) = _rows(world)
    assert row["status"] == "open" and row["offer"] is None     # still on the list, just no agent offer


def test_a_restatement_of_work_already_handed_gets_no_card(led, world, monkeypatch):
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    first = next(e for e in world.sent if e.kind == "offer")
    world.answers[world.find(first)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    handed = next(r for r in _rows(world) if r["status"] == "handed")
    # The next day's call restates it in other words: the model ties it to the handed row.
    cli = FakeCli(monkeypatch, lambda new, recent, doc: {"groups": [
        {"new": new, "attach_to": handed["id"], "deliverable": DELIVERABLE, "agent_can_do": True}]})
    _process(led, world, [RESTATED], monkeypatch,
             call_id="pocket:c2", when="2026-11-25T19:00:00Z")
    pipeline.file_register(led, world, now=NOW + 3600)
    assert [e.kind for e in world.sent].count("offer") == 1 and cli.calls == 1
    assert handed["id"] in cli.prompts[0]                    # the recent row was in the context
    new = next(r for r in _rows(world) if r["id"] != handed["id"])
    assert new["status"] == "handed" and new["owning_agent"] == handed["owning_agent"]


def test_a_restatement_of_an_open_offer_rides_on_that_card(led, world, monkeypatch):
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    first = next(e for e in world.sent if e.kind == "offer")
    lead = first.payload["obligation"]
    FakeCli(monkeypatch, lambda new, recent, doc: {"groups": [{"new": new, "attach_to": lead, "agent_can_do": True}]})
    _process(led, world, [RESTATED], monkeypatch,
             call_id="pocket:c2", when="2026-11-25T19:00:00Z")
    pipeline.file_register(led, world, now=NOW + 3600)
    assert [e.kind for e in world.sent].count("offer") == 1
    assert {r["card_id"] for r in _rows(world)} == {world.find(first)}
    world.answers[world.find(first)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    assert {r["status"] for r in _rows(world)} == {"handed"}


def test_a_failed_pass_offers_nothing_new_and_the_next_sweep_retries(led, world, monkeypatch):
    FakeCli(monkeypatch, lambda new, recent, doc: None)
    _process(led, world, RHEA, monkeypatch)
    with pytest.raises(pipeline.GroupingFailed):
        pipeline.file_register(led, world, now=NOW)
    assert [e for e in world.sent if e.kind == "offer"] == []  # never one card per row as a fallback
    assert {r["status"] for r in _rows(world)} == {"open"}
    FakeCli(monkeypatch, _one_job)
    pipeline.file_register(led, world, now=NOW + 300)
    assert [e.kind for e in world.sent].count("offer") == 1


def test_a_group_card_is_re_pushed_once_not_once_per_promise(led, world, monkeypatch):
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    for later in (NOW + 86400, NOW + 86400 + 300):         # overdue since Friday: the card comes back
        pipeline.file_register(led, world, now=later)
    assert len([e for e in world.sent if e.kind == "repush"]) == 1


def test_the_model_cannot_drop_invent_or_mix_people():
    rows = [{"id": "a", "person": "Rhea Vance", "person_key": "rhea vance", "what": "x"},
            {"id": "b", "person": "Rhea Vance", "person_key": "rhea vance", "what": "y"},
            {"id": "c", "person": "Dana Reyes", "person_key": "dana reyes", "what": "z"}]
    recent = [{"id": "r", "person": "Dana Reyes", "person_key": "dana reyes", "what": "w"}]
    groups = offer_groups.validate({"groups": [
        {"new": ["a", "c", "zz"], "deliverable": "One job"},        # mixes people + an invented id
        {"new": ["b"], "attach_to": "r", "deliverable": "Other"},   # attach to another person's row
    ]}, rows, recent)
    by = {tuple(g.new): g for g in groups}
    assert set(by) == {("a",), ("c",), ("b",)}
    assert by[("a",)].deliverable is None and by[("c",)].deliverable is None
    assert by[("b",)].attach_to is None and by[("b",)].deliverable == "Other"
    forgot = offer_groups.validate({"groups": []}, rows, recent)
    assert sorted(g.new[0] for g in forgot) == ["a", "b", "c"]


def test_spelling_variants_of_one_person_may_share_a_group(tmp_path, monkeypatch):
    client = tmp_path / "clients" / "acme" / "client.json"
    client.parent.mkdir(parents=True)
    client.write_text(json.dumps({"contacts": [{"name": "Marco Bellini", "aliases": ["Marco Belini", "Marco"]}]}))
    monkeypatch.setenv("POSTCALL_CLIENTS_DIR", str(tmp_path / "clients"))
    rows = [{"id": "a", "person": "Marco Bellini", "person_key": "marco bellini"},
            {"id": "b", "person": "Marco Belini", "person_key": "marco belini"}]
    (g,) = offer_groups.validate({"groups": [{"new": ["a", "b"], "deliverable": "Finish Marco's profiles"}]}, rows, [])
    assert g.new == ["a", "b"]


def test_off_by_default_keeps_one_offer_per_row(led, world, monkeypatch):
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    assert [e.kind for e in world.sent].count("offer") == 4


def test_the_promises_go_on_stdin_never_argv(monkeypatch):
    seen = {}

    def runner(argv, **kw):
        seen["argv"], seen["input"] = argv, kw["input"]
        return subprocess.CompletedProcess(argv, 0, '{"groups":[]}', "")

    rows = [{"id": "a", "person": WHO, "what": "Send Rhea the secret-sauce list", "status": "open"}]
    offer_groups.run(rows, [], {"a": [{"excerpt": '"' + LEADS + '"', "label": "Call: Sync"}]}, runner=runner)
    assert "secret-sauce" in seen["input"] and LEADS in seen["input"]
    assert not any("secret-sauce" in a or "executive" in a for a in seen["argv"])


def test_a_due_phrase_already_in_the_deliverable_is_not_repeated(led, world, monkeypatch):
    FakeCli(monkeypatch, lambda new, recent, doc: {"groups": [{"new": new, "agent_can_do": True,
        "deliverable": "Research the chamber members before the January 16 gala", "ready_by": "before the January 16 gala"}]})
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    (offer,) = [e for e in world.sent if e.kind == "offer"]
    assert offer.payload["question"].count("January 16 gala") == 1


# codex #1020 r1


@pytest.mark.parametrize("bad", [{"groups": [{"new": 42}]}, {"groups": [{"new": [{}]}]},
                                 {"groups": [{"new": ["x"], "attach_to": ["r"]}]}, {"groups": [7]}])
def test_malformed_model_output_never_crashes_filing(led, world, monkeypatch, bad):
    FakeCli(monkeypatch, lambda new, recent, doc: {**bad, "groups": [
        {**g, "new": new if g.get("new") == ["x"] else g["new"]} if isinstance(g, dict) else g for g in bad["groups"]]})
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)         # no TypeError: the row just keeps its own offer
    assert [e.kind for e in world.sent].count("offer") == 1


def test_an_orphaned_member_is_decided_again(led, world, monkeypatch):
    cli = FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA[:2], monkeypatch)
    rows = _rows(world)
    lead, member = rows[0]["id"], rows[1]["id"]
    # The pass saved the group, then the lead was dropped before its card went out.
    pipeline._save_groups({lead: {"lead": lead, "members": [member], "deliverable": DELIVERABLE},
                           member: {"member_of": lead}})
    acct.mark_dropped(lead, path=world.register_path)
    pipeline.file_register(led, world, now=NOW)
    assert cli.calls == 1 and member in cli.prompts[0]
    assert [e.payload["obligation"] for e in world.sent if e.kind == "offer"] == [member]


def test_a_later_yes_after_not_now_hands_the_declined_members_too(led, world, monkeypatch):
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    offer = next(e for e in world.sent if e.kind == "offer")
    apr = world.find(offer)
    world.answers[apr] = ("resumed", 2)
    pipeline.apply_register_answers(led, world)
    assert {r["status"] for r in _rows(world)} == {"declined"}
    # The card comes back (a confirmed repush = its next generation) and this time Shaw says Yes.
    led.plan(effects.Effect(f"repush:{offer.payload['obligation']}:s1", "repush",
                            {"request": apr, "seq": 1, "title": "t", "obligation": offer.payload["obligation"]}),
             call_id=None)
    led.run_pending(world)
    world.answers[apr] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    assert {r["status"] for r in _rows(world)} == {"handed"}


def test_two_people_sharing_a_first_name_are_never_one_person():
    rows = [{"id": "a", "person": "Alex Smith", "person_key": "alex smith"},
            {"id": "b", "person": "Alex Jones", "person_key": "alex jones"}]
    recent = [{"id": "r", "person": "Alex Smith", "person_key": "alex smith"}]
    groups = offer_groups.validate({"groups": [{"new": ["a", "b"], "deliverable": "One job"}]}, rows, recent)
    assert sorted(tuple(g.new) for g in groups) == [("a",), ("b",)]
    (g,) = offer_groups.validate({"groups": [{"new": ["b"], "attach_to": "r", "deliverable": "x"}]}, rows[1:], recent)
    assert g.attach_to is None


def test_nothing_rides_on_a_card_that_can_no_longer_be_answered(led, world, monkeypatch):
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    first = next(e for e in world.sent if e.kind == "offer")
    lead = first.payload["obligation"]
    world.answers[world.find(first)] = ("retired", None)       # retired, row still offered
    cli = FakeCli(monkeypatch, lambda new, recent, doc: {"groups": [
        {"new": new, "attach_to": lead, "deliverable": DELIVERABLE, "agent_can_do": True}]})
    _process(led, world, [RESTATED], monkeypatch, call_id="pocket:c2", when="2026-11-25T19:00:00Z")
    pipeline.file_register(led, world, now=NOW + 3600)
    assert lead not in cli.prompts[0]                          # a dead card is not offered as context
    assert [e.kind for e in world.sent].count("offer") == 2    # the restatement gets a card of its own


def test_a_finished_member_never_retires_the_card_the_others_ride_on(led, world, monkeypatch):
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    offer = next(e for e in world.sent if e.kind == "offer")
    member = next(r for r in _rows(world) if r["id"] != offer.payload["obligation"])
    monkeypatch.setattr(pipeline, "_finished_twin", lambda a, r, row: {"id": "t", "what": row["what"]}
                        if row["id"] == member["id"] else None)
    pipeline.file_register(led, world, now=NOW + 86400)
    assert [e for e in led.effects() if e["kind"] == "retire"] == []
    assert acct.get(member["id"], path=world.register_path)["status"] == "done"


def test_the_grouping_cli_keeps_the_sweep_lock(monkeypatch):
    seen = {}
    monkeypatch.setattr(effects, "_LOCK_FD", 97)

    def fake_run(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, '{"groups":[]}', "")

    monkeypatch.setattr(offer_groups.subprocess, "run", fake_run)
    offer_groups.run([{"id": "a", "person": WHO, "what": "w", "status": "open"}], [], {})
    assert 97 in seen.get("pass_fds", ())
