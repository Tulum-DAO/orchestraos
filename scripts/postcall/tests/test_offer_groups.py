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

    def send(self, effect):
        # approval.py retire takes only a pending card, which then reads as retired.
        if effect.kind == "retire" and self.request_answer(effect.payload["questionnaire"])[0] == "pending":
            self.answers[effect.payload["questionnaire"]] = ("retired", None)
        return super().send(effect)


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
                        "intentmagic_data": True,
                        "agent_can_do": True}]}


def test_four_parts_of_one_job_get_one_card_naming_the_job_and_its_owner(led, world, monkeypatch):
    cli = FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    offers = [e for e in world.sent if e.kind == "offer"]
    assert len(offers) == 1 and cli.calls == 1
    q, body = offers[0].payload["question"], offers[0].payload["summary"]
    # The Friday deadline is already past at NOW: no time is promised, and never a relative phrase.
    assert q == f"{WHO}: want pm-intentmagic to {DELIVERABLE[:1].lower() + DELIVERABLE[1:]}?"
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


def test_a_group_card_whose_promises_all_pass_retires_once_and_is_never_re_pushed(led, world, monkeypatch):
    """gm msg_cfa1b79f: no re-push. Every promise on the card is past its date, so none keeps it out for the
    others: after one reminder interval the card retires once and its rows drop."""
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    for later in (NOW + 86400, NOW + 86400 + 300, NOW + 4 * 86400 + 600, NOW + 4 * 86400 + 900):
        pipeline.file_register(led, world, now=later)
    assert [e for e in world.sent if e.kind in ("repush", "note")] == []
    (offer,) = [e for e in world.sent if e.kind == "offer"]
    assert [e.payload["questionnaire"] for e in world.sent if e.kind == "retire"] == [world.find(offer)]
    ids = [offer.payload["obligation"], *offer.payload["members"]]
    assert len(ids) > 1 and {acct.get(i, path=world.register_path)["status"] for i in ids} == {"dropped"}



def test_every_promise_marked_onto_the_group_card_starts_a_fresh_reminder_clock(led, world, monkeypatch):
    """#1043: the lead and every member lose an earlier card's stamp when they go on this card."""
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA, monkeypatch)
    for r in acct.open_obligations(path=world.register_path):
        acct._set(r["id"], world.register_path, last_reminded_at=NOW - 30 * 86400)   # stale, from an old card
    pipeline.file_register(led, world, now=NOW)
    (offer,) = [e for e in world.sent if e.kind == "offer"]
    ids = [offer.payload["obligation"], *offer.payload["members"]]
    assert len(ids) > 1
    rows = [acct.get(i, path=world.register_path) for i in ids]
    assert [(r["card_id"], r["last_reminded_at"]) for r in rows] == [(world.find(offer), None)] * len(ids)

def test_bad_model_output_fails_the_whole_pass_never_one_card_per_row():
    rows = [{"id": "a", "person": "Rhea Vance", "person_key": "rhea vance", "what": "x"},
            {"id": "b", "person": "Rhea Vance", "person_key": "rhea vance", "what": "y"},
            {"id": "c", "person": "Dana Reyes", "person_key": "dana reyes", "what": "z"}]
    recent = [{"id": "r", "person": "Dana Reyes", "person_key": "dana reyes", "what": "w"}]
    for bad in ({"groups": [{"new": ["a", "c"], "deliverable": "One job"}, {"new": ["b"], "deliverable": "B"}]},
                {"groups": []},                                            # every row left out
                {"groups": [{"new": ["a", "b"]}, {"new": ["c"], "deliverable": "C"}]},   # no deliverable
                {"groups": [{"new": 42}]}, {"groups": [{"new": [{}]}]}, {"groups": [7]},
                {"groups": [{"new": ["a", "b", "c"], "attach_to": ["r"], "deliverable": "x"}]}):
        with pytest.raises(offer_groups.BadOutput):
            offer_groups.validate(bad, rows, recent)
    ok = offer_groups.validate({"groups": [
        {"new": ["a", "b", "zz"], "deliverable": "One job"},                 # an invented id is ignored
        {"new": ["c"], "attach_to": "r", "deliverable": "Other"}]}, rows, recent)
    assert [g.new for g in ok] == [["a", "b"], ["c"]] and ok[1].attach_to == "r"
    (g,) = offer_groups.validate({"groups": [{"new": ["a", "b"], "attach_to": "r", "deliverable": "Job"}]},
                                 rows[:2], recent)
    assert g.attach_to is None and g.deliverable == "Job"                  # another person's row: refused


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


def test_a_title_carries_the_absolute_labelled_deadline_and_no_relative_words(led, world, monkeypatch):
    FakeCli(monkeypatch, lambda new, recent, doc: {"groups": [{"new": new, "agent_can_do": True,
        "deliverable": "Send Rhea the profile screenshots page tomorrow morning", "ready_by": "tomorrow morning"}]})
    _process(led, world, RHEA[:1], monkeypatch)              # due "by Friday" from a Tue 11-24 call
    wed = 1795615200                                          # Wed 2026-11-25 09:00 local: before the deadline
    pipeline.file_register(led, world, now=wed)
    (offer,) = [e for e in world.sent if e.kind == "offer"]
    q = offer.payload["question"]
    assert "tomorrow" not in q.lower() and "morning" not in q.lower()
    assert q.startswith(f"{WHO}: want postcall-dev to send Rhea the profile screenshots page by Fri Nov 27, ")
    assert q.endswith(" Local?")                              # the label from the location file


@pytest.mark.parametrize("text,want", [
    ("Send Rhea the page tomorrow morning", "Send Rhea the page"),
    ("Finish the deck by tonight", "Finish the deck"),
    ("Book review, next week", "Book review"),
    ("Build the audience", "Build the audience"),
    ("Tomorrow", "Tomorrow"),                                 # never cut to nothing
])
def test_relative_dates_are_stripped_from_a_deliverable(text, want):
    assert offer_groups.strip_relative(text) == want


def test_the_headless_child_gets_no_tmux_env(monkeypatch):
    monkeypatch.setenv("TMUX", "/tmp/tmux-1/default,1,0")
    monkeypatch.setenv("TMUX_PANE", "%7")
    seen = {}

    def runner(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, '{"groups":[]}', "")

    offer_groups.run([{"id": "a", "person": WHO, "what": "w", "status": "open"}], [], {}, runner=runner)
    assert "env" in seen and not [k for k in seen["env"] if k.startswith("TMUX")]
    assert seen["env"].get("PATH") == os.environ.get("PATH")   # the rest of the environment is kept



def test_the_grouping_child_gets_no_tools_no_mcp_no_settings_and_no_pane():
    """Its stdin carries promises and call quotes (outside speakers' words): the child must not be able to
    act, whatever binary POSTCALL_CLAUDE_BIN names (#1046)."""
    seen = []

    def runner(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, '{"groups":[]}', "")

    offer_groups.run([{"id": "a", "person": WHO, "what": "w", "status": "open"}], [], {}, runner=runner,
                     claude_bin="/opt/any-claude")
    (argv,) = seen
    flags = argv[argv.index("/opt/any-claude") + 1:]
    assert flags[flags.index("--tools") + 1] == ""                  # every tool disabled
    assert "--strict-mcp-config" in flags and flags[flags.index("--setting-sources") + 1] == "local"
    assert flags.index("--tools") < flags.index("-p")
    assert flags == ["--tools", "", "--strict-mcp-config", "--setting-sources", "local", "-p"]   # whole, once
    assert argv[:5] == ["env", "-u", "TMUX", "-u", "TMUX_PANE"]


# codex #1020 r1


@pytest.mark.parametrize("bad", [{"groups": [{"new": 42}]}, {"groups": [{"new": [{}]}]},
                                 {"groups": [{"new": "ID", "attach_to": ["r"]}]}, {"groups": [7]}, {"groups": []}])
def test_malformed_model_output_holds_the_rows_and_never_crashes_filing(led, world, monkeypatch, bad):
    FakeCli(monkeypatch, lambda new, recent, doc: json.loads(json.dumps(bad).replace('"ID"', json.dumps(new))))
    _process(led, world, RHEA[:2], monkeypatch)
    with pytest.raises(pipeline.GroupingFailed):
        pipeline.file_register(led, world, now=NOW)
    assert [e for e in world.sent if e.kind == "offer"] == []
    assert {r["status"] for r in _rows(world)} == {"open"}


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
    # (Sent before reminders stopped re-pushing: recorded as out, since no sweep sends one now.)
    rp = effects.Effect(f"repush:{offer.payload['obligation']}:s1", "repush",
                        {"request": apr, "seq": 1, "title": "t", "obligation": offer.payload["obligation"]})
    led.plan(rp, call_id=None)
    led._set_effect(rp.effect_id, "confirmed", world.send(rp))
    world.answers[apr] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    assert {r["status"] for r in _rows(world)} == {"handed"}


def test_two_people_sharing_a_first_name_are_never_one_person():
    rows = [{"id": "a", "person": "Avery Rivera", "person_key": "avery rivera"},
            {"id": "b", "person": "Avery Chen", "person_key": "avery chen"}]
    recent = [{"id": "r", "person": "Avery Rivera", "person_key": "avery rivera"}]
    with pytest.raises(offer_groups.BadOutput):
        offer_groups.validate({"groups": [{"new": ["a", "b"], "deliverable": "One job"}]}, rows, recent)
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


# codex #1020 r2


def test_a_held_group_offer_is_stopped_when_its_lead_is_dropped(led, world, monkeypatch):
    cli = FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA[:2], monkeypatch)
    rows = _rows(world)
    lead, member = rows[0]["id"], rows[1]["id"]
    pipeline._save_groups({lead: {"lead": lead, "members": [member], "deliverable": DELIVERABLE},
                           member: {"member_of": lead}})
    # The group's card is planned but held (quiet hours), then the lead is dropped.
    led.plan(effects.Effect(f"offer:{lead}", "offer", {"question": "q", "summary": "s", "options": ["Yes", "Not now"],
                                                      "obligation": lead, "members": [member],
                                                      "deliverable": DELIVERABLE}), call_id=None)
    acct.mark_dropped(lead, path=world.register_path)
    pipeline.file_register(led, world, now=NOW)
    offers = [e for e in world.sent if e.kind == "offer"]
    assert [e.payload["obligation"] for e in offers] == [member]          # one card for the member, not two
    assert {e["effect_id"]: e["state"] for e in led.effects()}[f"offer:{lead}"] == "obsolete"
    assert cli.calls == 1


def test_a_changed_row_voids_its_saved_group(led, world, monkeypatch):
    cli = FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA[:2], monkeypatch)
    rows = _rows(world)
    lead, member = rows[0]["id"], rows[1]["id"]
    pipeline._save_groups({lead: {"lead": lead, "members": [member], "deliverable": "Old job",
                                  "fps": {i: pipeline._fp(acct.get(i, path=world.register_path)) for i in (lead, member)}},
                           member: {"member_of": lead}})
    acct._set(member, world.register_path, what="Something else entirely")   # a re-extraction changed it
    pipeline.file_register(led, world, now=NOW)
    assert cli.calls == 1 and lead in cli.prompts[0] and member in cli.prompts[0]
    (offer,) = [e for e in world.sent if e.kind == "offer"]
    assert "Old job".lower() not in offer.payload["question"].lower()


@pytest.mark.parametrize("answer,want", [(("discarded", None), "dropped"), (("resumed", 2), "declined")])
def test_dismiss_and_not_now_reach_every_rider_even_when_the_lead_is_done(led, world, monkeypatch, answer, want):
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    offer = next(e for e in world.sent if e.kind == "offer")
    lead = offer.payload["obligation"]
    riders = [r["id"] for r in _rows(world) if r["id"] != lead]
    acct.mark_done(lead, path=world.register_path)             # its work finished on another row
    world.answers[world.find(offer)] = answer
    pipeline.apply_register_answers(led, world)
    assert acct.get(lead, path=world.register_path)["status"] == "done"
    assert {acct.get(r, path=world.register_path)["status"] for r in riders} == {want}


def test_an_attach_target_that_closes_during_the_pass_is_never_copied(led, world, monkeypatch):
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    first = next(e for e in world.sent if e.kind == "offer")
    world.answers[world.find(first)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    target = first.payload["obligation"]

    def reply(new, recent, doc):
        acct.mark_dropped(target, path=world.register_path)        # someone drops it mid-pass
        return {"groups": [{"new": new, "attach_to": target, "deliverable": DELIVERABLE, "agent_can_do": True}]}

    FakeCli(monkeypatch, reply)
    _process(led, world, [RESTATED], monkeypatch, call_id="pocket:c2", when="2026-11-25T19:00:00Z")
    pipeline.file_register(led, world, now=NOW + 3600)
    new = next(r for r in acct.open_obligations(path=world.register_path) if r["id"] != target)
    assert new["status"] == "offered"                             # its own card, never "dropped" by copy
    assert [e.kind for e in world.sent].count("offer") == 2


# codex #1020 r3


def test_a_voided_group_re_decided_with_the_same_lead_still_gets_its_card(led, world, monkeypatch):
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA[:2], monkeypatch)
    rows = _rows(world)
    lead, member = rows[0]["id"], rows[1]["id"]
    fps = {i: pipeline._fp(acct.get(i, path=world.register_path)) for i in (lead, member)}
    pipeline._save_groups({lead: {"lead": lead, "members": [member], "deliverable": "Old job", "fps": fps},
                           member: {"member_of": lead}})
    led.plan(effects.Effect(f"offer:{lead}", "offer", {"question": "old", "summary": "s", "options": ["Yes", "Not now"],
                                                      "obligation": lead, "members": [member]}), call_id=None)
    acct._set(member, world.register_path, what="Send Rhea the revised top-people list")   # changed while held
    FakeCli(monkeypatch, lambda new, recent, doc: {"groups": [{"new": [lead, member], "deliverable": DELIVERABLE,
                                                              "intentmagic_data": True, "agent_can_do": True}]})
    pipeline.file_register(led, world, now=NOW)
    offers = [e for e in world.sent if e.kind == "offer"]
    assert len(offers) == 1 and offers[0].payload["obligation"] == lead
    assert offers[0].effect_id == f"offer:{lead}:g2" and offers[0].payload["question"] != "old"


def test_an_attach_target_that_changes_between_check_and_write_is_never_copied(led, world, monkeypatch):
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    first = next(e for e in world.sent if e.kind == "offer")
    world.answers[world.find(first)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    target = first.payload["obligation"]
    snapshot = acct.get(target, path=world.register_path)          # handed, as the re-check sees it
    def reply(new, recent, doc):
        acct.mark_dropped(target, path=world.register_path)        # ...but it is dropped during the pass
        return {"groups": [{"new": new, "attach_to": target, "deliverable": DELIVERABLE, "agent_can_do": True}]}

    FakeCli(monkeypatch, reply)
    _process(led, world, [RESTATED], monkeypatch, call_id="pocket:c2", when="2026-11-25T19:00:00Z")
    real_get = acct.get
    monkeypatch.setattr(acct, "get", lambda oid, path=None: snapshot if oid == target else real_get(oid, path=path))
    pipeline.file_register(led, world, now=NOW + 3600)
    new = next(r for r in acct.open_obligations(path=world.register_path) if r["id"] != target)
    assert new["status"] == "open" and new["card_id"] is None        # left undecided, never "dropped"
    assert new["id"] not in pipeline._load_groups()


def test_a_row_changed_during_the_pass_is_not_grouped_on_stale_data(led, world, monkeypatch):
    _process(led, world, RHEA[:2], monkeypatch)
    member = _rows(world)[1]["id"]

    def reply(new, recent, doc):
        acct._set(member, world.register_path, what="Something else entirely")   # another writer, mid-pass
        return _one_job(new, recent, doc)

    cli = FakeCli(monkeypatch, reply)
    pipeline.file_register(led, world, now=NOW)
    assert [e for e in world.sent if e.kind == "offer"] == [] and pipeline._load_groups() == {}
    cli.reply = _one_job
    pipeline.file_register(led, world, now=NOW + 300)             # the next sweep decides it afresh
    assert cli.calls == 2 and [e.kind for e in world.sent].count("offer") == 1


def test_an_attach_target_whose_work_changes_during_the_pass_takes_no_rider(led, world, monkeypatch):
    """codex #1020 r4: the target is re-checked for person and work too, inside the same transaction."""
    FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    first = next(e for e in world.sent if e.kind == "offer")
    world.answers[world.find(first)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    target = first.payload["obligation"]

    def reply(new, recent, doc):
        acct._set(target, world.register_path, what="Plan the spring offsite")   # rewritten mid-pass
        return {"groups": [{"new": new, "attach_to": target, "deliverable": DELIVERABLE, "agent_can_do": True}]}

    FakeCli(monkeypatch, reply)
    _process(led, world, [RESTATED], monkeypatch, call_id="pocket:c2", when="2026-11-25T19:00:00Z")
    pipeline.file_register(led, world, now=NOW + 3600)
    new = next(r for r in acct.open_obligations(path=world.register_path) if r["id"] != target)
    assert new["status"] == "open" and new["card_id"] is None


# Cross-source grouping (gm msg_f3eb59d7 (b)): a call that restates a promise Shaw's messages already
# carry is folded into that row, so a message and a call about one job make one card, never two.


def _message_row(world, *, what="Share the caterer prospect sheet with Rhea", direction="asked",
                 offer="want an agent to build the caterer prospect sheet?", ref="intake:whatsapp#1"):
    return acct.record(person=WHO, what=what, direction=direction, source="intake:whatsapp", source_ref=ref,
                       excerpt="Can you share that caterer prospect sheet?", offer=offer, similar=False,
                       path=world.register_path)["id"]


def test_a_call_restating_an_open_message_offer_is_merged_into_it_with_no_card(led, world, monkeypatch):
    msg = _message_row(world)
    cli = FakeCli(monkeypatch, lambda new, recent, doc: {"groups": [
        {"new": new, "attach_to": msg, "deliverable": DELIVERABLE, "agent_can_do": True}]})
    _process(led, world, [RESTATED], monkeypatch)
    dup = next(r["id"] for r in _rows(world) if r["id"] != msg)
    pipeline.file_register(led, world, now=NOW)
    pipeline.file_register(led, world, now=NOW + 300)
    assert msg in [r["id"] for r in json.loads(cli.prompts[0].split("PROMISES:\n", 1)[1])["recent"]]
    assert [e for e in world.sent if e.kind == "offer"] == [] and cli.calls == 1
    (row,) = _rows(world)                                    # one row, still waiting for its own offer
    assert row["id"] == msg and row["status"] == "open" and row["card_id"] is None and row["offer"]
    assert sorted(e["source"] for e in acct.evidence(msg, path=world.register_path)) == ["intake:whatsapp", "postcall"]
    assert acct.get(dup, path=world.register_path)["status"] == "dropped"
    assert "merged" in [a["method"] for a in acct.attach_log(msg, path=world.register_path)]
    assert acct.needing_card(path=world.register_path, source_prefix="intake") == [row]   # intake still files it


def test_the_grouping_context_carries_asked_rows_and_open_message_offers(led, world, monkeypatch):
    offered = _message_row(world, what="Send Rhea the venue list", ref="intake:whatsapp#2")
    acct.mark_offered(offered, "apr_msg", path=world.register_path)
    waiting = _message_row(world, ref="intake:whatsapp#3")
    no_offer = _message_row(world, what="Call Rhea about dinner", offer=None, ref="intake:whatsapp#4")
    cli = FakeCli(monkeypatch, _one_job)
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    recent = [r["id"] for r in json.loads(cli.prompts[0].split("PROMISES:\n", 1)[1])["recent"]]
    assert offered in recent and waiting in recent and no_offer not in recent


def test_a_message_offer_carded_during_the_pass_takes_the_call_row_as_a_rider(led, world, monkeypatch):
    msg = _message_row(world)

    def reply(new, recent, doc):
        acct.mark_offered(msg, "apr_msg", path=world.register_path)    # intake files its card mid-pass
        return {"groups": [{"new": new, "attach_to": msg, "deliverable": DELIVERABLE, "agent_can_do": True}]}

    FakeCli(monkeypatch, reply)
    _process(led, world, [RESTATED], monkeypatch)
    dup = next(r["id"] for r in _rows(world) if r["id"] != msg)
    pipeline.file_register(led, world, now=NOW)
    row = acct.get(dup, path=world.register_path)
    assert row["status"] == "offered" and row["card_id"] == "apr_msg"   # rides on the message's card
    assert [e for e in world.sent if e.kind == "offer"] == []
    assert [e["source"] for e in acct.evidence(msg, path=world.register_path)] == ["intake:whatsapp"]


def test_a_message_offer_carded_between_check_and_write_is_never_merged_into(led, world, monkeypatch):
    msg = _message_row(world)
    snapshot = acct.get(msg, path=world.register_path)              # open, as the re-check sees it

    def reply(new, recent, doc):
        acct.mark_offered(msg, "apr_msg", path=world.register_path)    # ...but carded before the write
        return {"groups": [{"new": new, "attach_to": msg, "deliverable": DELIVERABLE, "agent_can_do": True}]}

    FakeCli(monkeypatch, reply)
    _process(led, world, [RESTATED], monkeypatch)
    dup = next(r["id"] for r in _rows(world) if r["id"] != msg)
    real_get = acct.get
    monkeypatch.setattr(acct, "get", lambda oid, path=None: snapshot if oid == msg else real_get(oid, path=path))
    monkeypatch.setattr(pipeline, "_waiting_elsewhere", lambda acct, reg, oid: oid == msg)
    pipeline.file_register(led, world, now=NOW)
    row = real_get(dup, path=world.register_path)
    assert row["status"] == "open" and row["card_id"] is None          # left undecided for the next sweep
    assert dup not in pipeline._load_groups() and [e for e in world.sent if e.kind == "offer"] == []
    assert [e["source"] for e in acct.evidence(msg, path=world.register_path)] == ["intake:whatsapp"]


def test_a_merge_never_hands_the_message_row_to_the_post_call_loop(led, world, monkeypatch):
    """codex r1: the call was recorded BEFORE the message row, so its sighting is older; after the merge the
    message's source still files the one card (needing_card goes by the first sighting)."""
    _process(led, world, [RESTATED], monkeypatch)
    dup = _rows(world)[0]["id"]
    msg = _message_row(world)
    FakeCli(monkeypatch, lambda new, recent, doc: {"groups": [
        {"new": new, "attach_to": msg, "deliverable": DELIVERABLE, "agent_can_do": True}]})
    pipeline.file_register(led, world, now=NOW)
    assert acct.get(dup, path=world.register_path)["status"] == "dropped"
    assert acct.needing_card(path=world.register_path, source_prefix="postcall") == []
    assert [r["id"] for r in acct.needing_card(path=world.register_path, source_prefix="intake")] == [msg]
    pipeline.file_register(led, world, now=NOW + 300)
    assert [e for e in world.sent if e.kind == "offer"] == []


def test_the_same_batch_failing_three_sweeps_running_mails_gm_once(led, world, monkeypatch):
    """gm msg_c6582306: each failed batch is logged by id; the same batch failing 3 sweeps in a row mails gm."""
    cli = FakeCli(monkeypatch, lambda new, recent, doc: None)
    _process(led, world, RHEA, monkeypatch)
    msgs = []
    for k in range(4):
        with pytest.raises(pipeline.GroupingFailed) as e:
            pipeline.file_register(led, world, now=NOW + k * 300)
        msgs.append(str(e.value))
    assert "batch " in msgs[0] and "1 in a row" in msgs[0] and "3 in a row" in msgs[2]
    notices = [x for x in world.sent if x.kind == "notice" and x.payload["to"] == "gm"]
    assert len(notices) == 1 and "3 sweeps running" in notices[0].payload["subject"]
    cli.reply = _one_job
    pipeline.file_register(led, world, now=NOW + 3000)
    assert not os.path.exists(os.path.join(effects.state_dir(), "offer-groups-failures.json"))


def test_a_failed_batch_whose_work_changed_starts_a_new_streak(led, world, monkeypatch):
    FakeCli(monkeypatch, lambda new, recent, doc: None)
    _process(led, world, RHEA[:1], monkeypatch)
    oid = _rows(world)[0]["id"]
    for k in range(2):
        with pytest.raises(pipeline.GroupingFailed):
            pipeline.file_register(led, world, now=NOW + k * 300)
    acct._set(oid, world.register_path, what="Send Rhea the revised lead pack")
    with pytest.raises(pipeline.GroupingFailed) as e:
        pipeline.file_register(led, world, now=NOW + 900)
    assert "1 in a row" in str(e.value)
    assert [x for x in world.sent if x.kind == "notice"] == []


def test_a_sweep_with_nothing_waiting_ends_the_failure_streak(led, world, monkeypatch):
    FakeCli(monkeypatch, lambda new, recent, doc: None)
    _process(led, world, RHEA[:1], monkeypatch)
    oid = _rows(world)[0]["id"]
    offer = _rows(world)[0]["offer"]
    for k in range(2):
        with pytest.raises(pipeline.GroupingFailed):
            pipeline.file_register(led, world, now=NOW + k * 300)
    acct._set(oid, world.register_path, offer=None)
    pipeline.file_register(led, world, now=NOW + 600)                # nothing waiting
    acct._set(oid, world.register_path, offer=offer)
    with pytest.raises(pipeline.GroupingFailed) as e:
        pipeline.file_register(led, world, now=NOW + 900)
    assert "1 in a row" in str(e.value)
