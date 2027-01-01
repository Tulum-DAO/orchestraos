"""Per-row dispatch coverage (issue #1027, from codex prep r4 findings 2 and 3): when a group's dispatch goes
out, on a Yes to its card or as a prep hand-off, every row it carried is recorded as covered, with the person
and work it was covered on. Whatever the flags say later:
  - a covered row reopened by hand with the same person and work never gets a card or a second dispatch;
  - a Yes on a card filed before the coverage existed never dispatches a covered row's work again;
  - a covered row whose work was rewritten leaves its old group and is decided afresh, and the original
    job's commitment is never decided again.
The grouping pass is a fake CLI here. All data is synthetic."""
import pytest

from accountability import ledger as acct
from accountability import card_shape
from postcall import pipeline
from postcall.effects import Effect

from .test_offer_groups import (DELIVERABLE, NOW, RHEA, FakeCli, _item, _process, _rows, grouping_on,  # noqa: F401
                                led, world)

NEW_JOB = "Write Rhea's catering market brief: who books caterers and when"


def _job(prep):
    def reply(new, recent, doc):
        return {"groups": [{"new": new, "attach_to": "", "deliverable": DELIVERABLE, "intentmagic_data": True,
                            "agent_can_do": True, "prep": prep}]}
    return reply


def _afresh(new, recent, doc):
    """The second pass: a rewritten row is its own new job."""
    return {"groups": [{"new": new, "attach_to": "", "deliverable": NEW_JOB, "intentmagic_data": True,
                        "agent_can_do": True, "prep": False}]}


def _dispatched(world):
    return [e for e in world.sent if e.kind == "dispatch"]


def _offers(world):
    return [e for e in world.sent if e.kind == "offer"]


def _sweep(led, world, now):
    pipeline.file_register(led, world, now=now)
    pipeline.apply_register_answers(led, world)


def _handed_by_yes(led, world, monkeypatch):
    """One group card, Yes: the whole job dispatched once, every row handed."""
    FakeCli(monkeypatch, _job(False))
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    (offer,) = _offers(world)
    world.answers[world.find(offer)] = ("resumed", 1)
    pipeline.apply_register_answers(led, world)
    assert len(_dispatched(world)) == 1 and {r["status"] for r in _rows(world)} == {"handed"}
    return offer.payload["obligation"], offer.payload["members"]


def _handed_by_prep(led, world, monkeypatch):
    """One prep job: handed at once with no card, one dispatch."""
    monkeypatch.setenv("POSTCALL_PREP_DEFAULT", "1")
    FakeCli(monkeypatch, _job(True))
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    assert _offers(world) == [] and len(_dispatched(world)) == 1
    (lead,) = [k for k, v in pipeline._load_groups().items() if v.get("lead") == k]
    return lead, pipeline._load_groups()[lead]["members"]


def _reopen(world, oid, **cols):
    """Someone reopens a handed row by hand: open again, no card."""
    acct._set(oid, world.register_path, status="open", card_id=None, **cols)


PATHS = [("yes", _handed_by_yes), ("prep", _handed_by_prep)]


@pytest.mark.parametrize("path", [p for _, p in PATHS], ids=[n for n, _ in PATHS])
def test_every_row_a_group_dispatch_carried_is_covered_with_its_person_and_work(led, world, monkeypatch, path):
    lead, members = path(led, world, monkeypatch)
    cov = led.coverage()
    assert set(cov) == {lead, *members}
    for i in (lead, *members):
        assert cov[i]["fp"] == pipeline._fp(acct.get(i, path=world.register_path))
        assert cov[i]["lead"] == lead
    assert len({c["src"] for c in cov.values()}) == 1


@pytest.mark.parametrize("grouping", [True, False], ids=["grouping-on", "grouping-off"])
@pytest.mark.parametrize("path", [p for _, p in PATHS], ids=[n for n, _ in PATHS])
@pytest.mark.parametrize("which", ["member", "lead"])
def test_a_covered_row_reopened_unchanged_gets_no_card_and_no_second_dispatch(led, world, monkeypatch, path,
                                                                               grouping, which):
    lead, members = path(led, world, monkeypatch)
    cli = FakeCli(monkeypatch, _afresh)
    if not grouping:
        monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
        monkeypatch.delenv("POSTCALL_PREP_DEFAULT", raising=False)
    oid = members[0] if which == "member" else lead
    _reopen(world, oid)
    for n in range(1, 4):
        world.answers.update({world.find(o): ("resumed", 1) for o in _offers(world)})
        _sweep(led, world, NOW + 300 * n)
    assert len(_offers(world)) == (1 if path is _handed_by_yes else 0)
    assert len(_dispatched(world)) == 1
    assert cli.calls == 0
    assert acct.get(oid, path=world.register_path)["status"] == "open"     # his reopen stands; nothing new goes out


@pytest.mark.parametrize("which", ["member", "lead"])
@pytest.mark.parametrize("path", [p for _, p in PATHS], ids=[n for n, _ in PATHS])
def test_a_rewritten_covered_row_leaves_its_old_group_and_is_decided_afresh(led, world, monkeypatch, path, which):
    lead, members = path(led, world, monkeypatch)
    job_key = led._commitment(_dispatched(world)[0].payload["key"])
    cli = FakeCli(monkeypatch, _afresh)
    member = members[0] if which == "member" else lead
    _reopen(world, member, what="Brief Rhea on who books caterers and when")
    pipeline.file_register(led, world, now=NOW + 300)
    assert cli.calls == 1 and [member] == [r["id"] for r in _new_rows(cli)]
    before = 1 if path is _handed_by_yes else 0
    (offer,) = [o for o in _offers(world)[before:] if o.payload["obligation"] == member]   # its own new card
    world.answers[world.find(offer)] = ("resumed", 1)
    _sweep(led, world, NOW + 600)
    _sweep(led, world, NOW + 900)
    dispatched = _dispatched(world)
    assert led._commitment(dispatched[0].payload["key"])["decision_src"] == job_key["decision_src"]  # never re-decided
    rest = [i for i in (lead, *members) if i != member]
    assert all(led.coverage()[i]["src"] == job_key["decision_src"] for i in rest)    # the old job stays covered
    first, second = dispatched
    assert second.payload["agent_work"].startswith(NEW_JOB)
    assert second.payload["key"] != first.payload["key"]
    if which == "lead":                  # its own commitment went with the old job: the new work gets a fresh one
        assert second.payload["key"].startswith(f"rework:{member}:")
    assert led.coverage()[member]["fp"] == pipeline._fp(acct.get(member, path=world.register_path))
    assert led.coverage()[member]["src"] == world.find(offer)


def test_a_rewritten_covered_row_gets_its_own_card_with_grouping_off(led, world, monkeypatch):
    lead, members = _handed_by_yes(led, world, monkeypatch)
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    _reopen(world, members[0], what="Brief Rhea on who books caterers and when")
    pipeline.file_register(led, world, now=NOW + 300)
    assert [o.payload["obligation"] for o in _offers(world)][1:] == [members[0]]


def test_a_yes_on_a_card_filed_before_the_coverage_never_dispatches_covered_work_again(led, world, monkeypatch):
    lead, members = _handed_by_yes(led, world, monkeypatch)
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    member = members[0]
    _reopen(world, member)
    # A card for the member that was already out before its row was covered (older code, another loop).
    row = acct.get(member, path=world.register_path)
    c = card_shape.offer_card(row, acct.evidence(member, path=world.register_path), decide_by="soon", tz="UTC")
    led.plan(Effect(f"offer:{member}", "offer", {**c, "obligation": member}), call_id=None)
    led.run_pending(world)
    (late,) = [o for o in _offers(world) if o.payload["obligation"] == member]
    world.answers[world.find(late)] = ("resumed", 1)
    assert pipeline.apply_register_answers(led, world) == []
    pipeline.apply_register_answers(led, world)
    assert len(_dispatched(world)) == 1
    assert acct.get(member, path=world.register_path)["status"] == "handed"


def test_a_group_yes_lists_no_covered_row_in_its_job(led, world, monkeypatch):
    """A card filed before coverage existed can carry a member another dispatch already covered: the Yes sends
    the job without it."""
    lead, members = _handed_by_yes(led, world, monkeypatch)
    # Forget the rest of the job's coverage: they stand for rows never dispatched.
    con = led._conn()
    with con:
        con.execute("DELETE FROM coverage WHERE obligation_id<>?", (members[0],))
    con.close()
    assert pipeline._uncovered(led, acct, world.register_path, members, "apr_other") == members[1:]
    assert pipeline._uncovered(led, acct, world.register_path, members, led.coverage()[members[0]]["src"]) == members
    acct._set(members[0], world.register_path, what="Something else now")       # rewritten: no longer covered
    assert pipeline._uncovered(led, acct, world.register_path, members, "apr_other") == members


def test_a_group_card_filed_before_the_coverage_sends_its_job_without_the_covered_member(led, world, monkeypatch):
    lead, members = _handed_by_yes(led, world, monkeypatch)
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    covered = acct.get(members[0], path=world.register_path)
    extra = _item("And I'll map the wedding planners in the area too.", "draft a list of local wedding planners",
                  deliverable="planner list", text="Map the wedding planners near Rhea")
    _process(led, world, [extra], monkeypatch, call_id="pocket:c2", content_hash="h2")
    (new,) = [r for r in _rows(world) if r["what"] == "Map the wedding planners near Rhea"]
    # One card for the new row that also lists the covered member (filed by code from before the coverage).
    c = card_shape.offer_card(new, acct.evidence(new["id"], path=world.register_path), decide_by="soon", tz="UTC")
    led.plan(Effect(f"offer:{new['id']}", "offer", {**c, "obligation": new["id"], "members": [covered["id"]],
                                                    "deliverable": NEW_JOB}), call_id=None)
    led.run_pending(world)
    world.answers[world.find(_offers(world)[-1])] = ("resumed", 1)
    assert pipeline.apply_register_answers(led, world) == []
    pipeline.apply_register_answers(led, world)
    first, second = _dispatched(world)
    assert second.payload["agent_work"].startswith(NEW_JOB) and covered["what"] not in second.payload["agent_work"]
    assert led.coverage()[covered["id"]]["src"] == led._commitment(first.payload["key"])["decision_src"]


def test_a_yes_on_a_covered_lead_gives_an_uncovered_rider_back_never_handed_with_nothing_sent(led, world, monkeypatch):
    lead, members = _handed_by_yes(led, world, monkeypatch)
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    _reopen(world, lead)
    extra = _item("And I'll map the wedding planners in the area too.", "draft a list of local wedding planners",
                  deliverable="planner list", text="Map the wedding planners near Rhea")
    _process(led, world, [extra], monkeypatch, call_id="pocket:c2", content_hash="h2")
    (rider,) = [r for r in _rows(world) if r["what"] == "Map the wedding planners near Rhea"]
    # A card for the covered lead filed before the coverage, with the new row riding on it.
    row = acct.get(lead, path=world.register_path)
    c = card_shape.offer_card(row, acct.evidence(lead, path=world.register_path), decide_by="soon", tz="UTC")
    led.plan(Effect(f"offer:{lead}:late", "offer", {**c, "obligation": lead}), call_id=None)
    led.run_pending(world)
    card = world.find(_offers(world)[-1])
    for i in (lead, rider["id"]):
        acct.mark_offered(i, card, path=world.register_path)
    state = pipeline._load_groups()
    state[rider["id"]] = {"member_of": lead}                          # it rode on the lead's group (codex r2)
    pipeline._save_groups(state)
    world.answers[card] = ("resumed", 1)
    assert pipeline.apply_register_answers(led, world) == []
    assert len(_dispatched(world)) == 1
    assert acct.get(lead, path=world.register_path)["status"] == "handed"
    back = acct.get(rider["id"], path=world.register_path)
    assert (back["status"], back["card_id"]) == ("open", None)        # decided again on its own, next sweep
    monkeypatch.setenv("POSTCALL_OFFER_GROUPS", "1")
    FakeCli(monkeypatch, _afresh)
    pipeline.file_register(led, world, now=NOW + 300)
    assert _offers(world)[-1].payload["obligation"] == rider["id"]


def test_a_crash_after_the_decision_keeps_the_coverage_it_was_decided_with(led, world, monkeypatch):
    """codex #1030 r1: the coverage is written with the decision, from the rows as the dispatch carried them; a
    crash before the rows are handed, then a rewrite, never records work the dispatch did not carry."""
    FakeCli(monkeypatch, _job(False))
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    (offer,) = _offers(world)
    card = world.find(offer)
    member = offer.payload["members"][0]
    carried = pipeline._fp(acct.get(member, path=world.register_path))
    world.answers[card] = ("resumed", 1)
    real = acct.mark_handed
    monkeypatch.setattr(acct, "mark_handed", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    assert pipeline.apply_register_answers(led, world)                 # the crash is reported
    monkeypatch.setattr(acct, "mark_handed", real)
    cov = led.coverage()
    assert set(cov) == {offer.payload["obligation"], *offer.payload["members"]} and cov[member]["fp"] == carried
    acct._set(member, world.register_path, what="Brief Rhea on who books caterers and when")
    assert pipeline.apply_register_answers(led, world) == []
    assert led.coverage()[member]["fp"] == carried
    assert len(_dispatched(world)) == 1
    # codex #1030 r5: the rewritten member is never handed on a dispatch that did not carry its new work; it is freed
    # and its new work goes out on its own.
    row = acct.get(member, path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None)
    assert {r["status"] for r in _rows(world) if r["id"] != member} == {"handed"}
    cli = FakeCli(monkeypatch, _afresh)
    pipeline.file_register(led, world, now=NOW + 300)
    assert cli.calls == 1 and [member] == [r["id"] for r in _new_rows(cli)]
    world.answers[world.find(_offers(world)[-1])] = ("resumed", 1)
    _sweep(led, world, NOW + 600)
    first, second = _dispatched(world)
    assert second.payload["key"].startswith(f"rework:{member}:") and second.payload["agent_work"].startswith(NEW_JOB)


REWRITE = "Brief Rhea on who books caterers and when"


def test_a_rewritten_prep_lead_picked_as_prep_again_sends_its_new_work(led, world, monkeypatch):
    """codex #1030 r2: the old prep decision has the same source (prep:<lead>); it is never taken for the new work."""
    lead, members = _handed_by_prep(led, world, monkeypatch)

    def again(new, recent, doc):
        return {"groups": [{"new": new, "attach_to": "", "deliverable": NEW_JOB, "intentmagic_data": True,
                            "agent_can_do": True, "prep": True}]}
    FakeCli(monkeypatch, again)
    _reopen(world, lead, what=REWRITE)
    pipeline.file_register(led, world, now=NOW + 300)
    pipeline.file_register(led, world, now=NOW + 600)
    first, second = _dispatched(world)
    assert second.payload["key"].startswith(f"rework:{lead}:") and second.payload["agent_work"].startswith(NEW_JOB)
    assert acct.get(lead, path=world.register_path)["status"] == "handed"


def test_with_grouping_off_a_rewritten_lead_is_asked_and_sent_as_rewritten(led, world, monkeypatch):
    """codex #1030 r2: its recorded offer names the old work; the card and the dispatch carry the new work."""
    lead, members = _handed_by_yes(led, world, monkeypatch)
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    _reopen(world, lead, what=REWRITE)
    pipeline.file_register(led, world, now=NOW + 300)
    card = _offers(world)[-1]
    assert card.payload["obligation"] == lead and "brief rhea on who books caterers" in card.payload["question"].lower()
    world.answers[world.find(card)] = ("resumed", 1)
    real = acct.mark_handed
    monkeypatch.setattr(acct, "mark_handed", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    assert pipeline.apply_register_answers(led, world)                 # crash after the decision
    monkeypatch.setattr(acct, "mark_handed", real)
    assert pipeline.apply_register_answers(led, world) == []           # the retry finds its fresh commitment again
    first, second = _dispatched(world)
    assert second.payload["agent_work"] == REWRITE and DELIVERABLE not in second.payload["agent_work"]
    assert acct.get(lead, path=world.register_path)["status"] == "handed"
    pipeline.apply_register_answers(led, world)
    assert len(_dispatched(world)) == 2


def test_every_freed_rider_loses_its_old_group(led, world, monkeypatch):
    """codex #1030 r3: two uncovered riders on a covered lead's card both leave the old group."""
    lead, members = _handed_by_yes(led, world, monkeypatch)
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    _reopen(world, lead)
    extra = [_item("And I'll map the wedding planners in the area too.", "draft a list of local wedding planners",
                   deliverable="planner list", text="Map the wedding planners near Rhea"),
             _item("I'll also list the venues that book caterers.", "draft a list of venues that book caterers",
                   deliverable="venue list", text="List the venues near Rhea that book caterers")]
    _process(led, world, extra, monkeypatch, call_id="pocket:c2", content_hash="h2")
    riders = [r["id"] for r in _rows(world) if r["what"] in {e["commitment_text"] for e in extra}]
    row = acct.get(lead, path=world.register_path)
    c = card_shape.offer_card(row, acct.evidence(lead, path=world.register_path), decide_by="soon", tz="UTC")
    led.plan(Effect(f"offer:{lead}:late", "offer", {**c, "obligation": lead}), call_id=None)
    led.run_pending(world)
    card = world.find(_offers(world)[-1])
    state = pipeline._load_groups()
    for i in (lead, *riders):
        acct.mark_offered(i, card, path=world.register_path)
    for i in riders:
        state[i] = {"member_of": lead}
    pipeline._save_groups(state)
    world.answers[card] = ("resumed", 1)
    assert pipeline.apply_register_answers(led, world) == []
    assert not set(riders) & set(pipeline._load_groups())


def test_a_crash_between_undoing_the_old_decision_and_noting_the_rewrite_is_redone(led, world, monkeypatch):
    """codex #1030 r3: the rewrite is noted last, so a retry still sees it and cleans up again."""
    lead, members = _handed_by_yes(led, world, monkeypatch)
    member = members[0]
    _reopen(world, member, what=REWRITE)
    real = led.mark_rewrite_seen

    def release_then_crash(*a, **k):
        real(*a, **k)
        raise RuntimeError("crash")
    monkeypatch.setattr(led, "mark_rewrite_seen", release_then_crash)
    with pytest.raises(RuntimeError):
        pipeline.file_register(led, world, now=NOW + 300)
    monkeypatch.setattr(led, "mark_rewrite_seen", real)
    cli = FakeCli(monkeypatch, _afresh)
    pipeline.file_register(led, world, now=NOW + 600)
    assert cli.calls == 1 and [member] == [r["id"] for r in _new_rows(cli)]
    assert _offers(world)[-1].payload["obligation"] == member


def test_a_covered_row_rewritten_on_its_own_pending_card_sends_the_new_work(led, world, monkeypatch):
    """codex #1030 r3 + r9: still offered on its own card when another dispatch covered the work that card shows, then
    rewritten: the Yes sends nothing twice and frees the row; its rewritten work goes out on its own fresh commitment,
    never its recorded one."""
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    (own,) = _offers(world)
    oid = own.payload["obligation"]
    led.cover({oid: pipeline._fp(acct.get(oid, path=world.register_path))}, "apr_other_group", "obl_other")
    acct._set(oid, world.register_path, what=REWRITE)
    world.answers[world.find(own)] = ("resumed", 1)
    assert pipeline.apply_register_answers(led, world) == []
    assert _dispatched(world) == []
    row = acct.get(oid, path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None)
    pipeline.file_register(led, world, now=NOW + 300)
    world.answers[world.find(_offers(world)[-1])] = ("resumed", 1)
    _sweep(led, world, NOW + 600)
    (d,) = _dispatched(world)
    assert d.payload["key"].startswith(f"rework:{oid}:") and d.payload["agent_work"] == REWRITE


def test_a_covered_row_reopened_is_never_put_back_on_an_older_unanswered_card(led, world, monkeypatch):
    """codex #1030 r4: the post-run re-mark loop never puts a row another dispatch carries back on a card."""
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    (own,) = _offers(world)                                  # sent, never answered
    oid = own.payload["obligation"]
    led.cover({oid: pipeline._fp(acct.get(oid, path=world.register_path))}, "apr_other_group", "obl_other")
    _reopen(world, oid)
    pipeline.file_register(led, world, now=NOW + 300)
    row = acct.get(oid, path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None)


def test_a_crash_before_a_rider_is_freed_never_strands_it_in_its_old_group(led, world, monkeypatch):
    """codex #1030 r4: the rider's old grouping entry goes before the rider is freed."""
    lead, members = _handed_by_yes(led, world, monkeypatch)
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    _reopen(world, lead)
    extra = _item("And I'll map the wedding planners in the area too.", "draft a list of local wedding planners",
                  deliverable="planner list", text="Map the wedding planners near Rhea")
    _process(led, world, [extra], monkeypatch, call_id="pocket:c2", content_hash="h2")
    (rider,) = [r["id"] for r in _rows(world) if r["what"] == "Map the wedding planners near Rhea"]
    row = acct.get(lead, path=world.register_path)
    c = card_shape.offer_card(row, acct.evidence(lead, path=world.register_path), decide_by="soon", tz="UTC")
    led.plan(Effect(f"offer:{lead}:late", "offer", {**c, "obligation": lead}), call_id=None)
    led.run_pending(world)
    card = world.find(_offers(world)[-1])
    for i in (lead, rider):
        acct.mark_offered(i, card, path=world.register_path)
    state = pipeline._load_groups()
    state[rider] = {"member_of": lead}
    pipeline._save_groups(state)
    real = acct._set

    def crash_after_freeing(oid, path=None, **cols):
        real(oid, path, **cols)
        if oid == rider:
            raise RuntimeError("crash")
    monkeypatch.setattr(acct, "_set", crash_after_freeing)
    world.answers[card] = ("resumed", 1)
    assert pipeline.apply_register_answers(led, world)                 # the crash is reported
    monkeypatch.setattr(acct, "_set", real)
    assert rider not in pipeline._load_groups()


def test_a_reworked_lead_rewritten_again_in_a_crash_window_is_freed_on_the_retry(led, world, monkeypatch):
    """codex #1030 r6: the retry finds this card's own decision whatever the row says now, and frees the row."""
    lead, members = _handed_by_yes(led, world, monkeypatch)
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    _reopen(world, lead, what=REWRITE)
    pipeline.file_register(led, world, now=NOW + 300)
    card = world.find(_offers(world)[-1])
    world.answers[card] = ("resumed", 1)
    real = acct.mark_handed
    monkeypatch.setattr(acct, "mark_handed", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    assert pipeline.apply_register_answers(led, world)                 # decided, then the crash
    monkeypatch.setattr(acct, "mark_handed", real)
    acct._set(lead, world.register_path, what="Map the wedding planners near Rhea")    # rewritten again meanwhile
    assert pipeline.apply_register_answers(led, world) == []
    row = acct.get(lead, path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None)          # freed: its newest work goes out on its own
    assert len(_dispatched(world)) == 2
    pipeline.file_register(led, world, now=NOW + 600)
    world.answers[world.find(_offers(world)[-1])] = ("resumed", 1)
    _sweep(led, world, NOW + 900)
    third = _dispatched(world)[-1]
    assert len(_dispatched(world)) == 3 and third.payload["agent_work"] == "Map the wedding planners near Rhea"


def test_a_row_reopened_after_not_now_gets_a_new_card_whose_yes_dispatches(led, world, monkeypatch):
    """codex #1030 r7: the earlier card's "Not now" never blocks the Yes on the row's new card."""
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    _process(led, world, RHEA[:1], monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    (first,) = _offers(world)
    oid = first.payload["obligation"]
    world.answers[world.find(first)] = ("resumed", 2)
    assert pipeline.apply_register_answers(led, world) == []
    assert acct.get(oid, path=world.register_path)["status"] == "declined"
    _reopen(world, oid)
    pipeline.file_register(led, world, now=NOW + 300)
    second = _offers(world)[-1]
    assert second is not first and second.payload["obligation"] == oid
    world.answers[world.find(second)] = ("resumed", 1)
    assert pipeline.apply_register_answers(led, world) == []
    pipeline.apply_register_answers(led, world)
    assert len(_dispatched(world)) == 1 and acct.get(oid, path=world.register_path)["status"] == "handed"


def test_a_row_rewritten_back_to_work_already_dispatched_is_still_covered(led, world, monkeypatch):
    """codex #1030 r8: every work a row was dispatched on stays covered; a rewrite back to it gets no card."""
    lead, members = _handed_by_yes(led, world, monkeypatch)
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    original = acct.get(lead, path=world.register_path)["what"]
    _reopen(world, lead, what=REWRITE)
    pipeline.file_register(led, world, now=NOW + 300)
    world.answers[world.find(_offers(world)[-1])] = ("resumed", 1)
    _sweep(led, world, NOW + 600)
    assert len(_dispatched(world)) == 2                                # the rewritten work went out once
    offers = len(_offers(world))
    _reopen(world, lead, what=original)                                # back to the work the first job carried
    for n in range(3, 6):
        world.answers.update({world.find(o): ("resumed", 1) for o in _offers(world)})
        _sweep(led, world, NOW + 300 * n)
    assert len(_offers(world)) == offers and len(_dispatched(world)) == 2
    _reopen(world, lead, what=REWRITE)                                 # and back to the rework's work again
    _sweep(led, world, NOW + 1800)
    assert len(_offers(world)) == offers and len(_dispatched(world)) == 2


def test_a_row_edited_while_its_card_is_pending_is_covered_on_what_the_card_showed(led, world, monkeypatch):
    """codex #1030 r9: the Yes sends and covers the work the card showed; the row's later edit is freed and decided
    afresh, never marked covered."""
    lead, members = _handed_by_yes(led, world, monkeypatch)
    _reopen(world, lead, what=REWRITE)
    FakeCli(monkeypatch, _afresh)
    pipeline.file_register(led, world, now=NOW + 300)
    card = _offers(world)[-1]
    assert card.payload["obligation"] == lead and card.payload["deliverable"] == NEW_JOB
    shown = pipeline._fp(acct.get(lead, path=world.register_path))
    later = "Map the wedding planners near Rhea"
    acct._set(lead, world.register_path, what=later)                   # edited while the card waits
    world.answers[world.find(card)] = ("resumed", 1)
    assert pipeline.apply_register_answers(led, world) == []
    second = _dispatched(world)[-1]
    assert len(_dispatched(world)) == 2 and second.payload["agent_work"].startswith(NEW_JOB)
    fps = led.coverage()[lead]["fps"]
    assert shown in fps and pipeline._fp(acct.get(lead, path=world.register_path)) not in fps
    row = acct.get(lead, path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None)          # freed: the later edit is decided afresh
    FakeCli(monkeypatch, _afresh)
    pipeline.file_register(led, world, now=NOW + 600)
    world.answers[world.find(_offers(world)[-1])] = ("resumed", 1)
    _sweep(led, world, NOW + 900)
    assert len(_dispatched(world)) == 3


def test_a_group_yes_sends_each_member_as_the_card_showed_it(led, world, monkeypatch):
    """codex #1030 r10: the job text and the coverage both follow the card; a member edited while it waited is
    freed and decided afresh, never sent twice."""
    FakeCli(monkeypatch, _job(False))
    _process(led, world, RHEA, monkeypatch)
    pipeline.file_register(led, world, now=NOW)
    (offer,) = _offers(world)
    member = offer.payload["members"][0]
    shown = acct.get(member, path=world.register_path)["what"]
    acct._set(member, world.register_path, what=REWRITE)
    world.answers[world.find(offer)] = ("resumed", 1)
    assert pipeline.apply_register_answers(led, world) == []
    (d,) = _dispatched(world)
    assert shown in d.payload["agent_work"] and REWRITE not in d.payload["agent_work"]
    row = acct.get(member, path=world.register_path)
    assert (row["status"], row["card_id"]) == ("open", None)
    FakeCli(monkeypatch, _afresh)
    pipeline.file_register(led, world, now=NOW + 300)
    world.answers[world.find(_offers(world)[-1])] = ("resumed", 1)
    _sweep(led, world, NOW + 600)
    first, second = _dispatched(world)
    assert second.payload["agent_work"].startswith(NEW_JOB)


def test_a_member_edited_back_to_covered_work_after_its_card_still_covers_what_the_card_sent(led, world, monkeypatch):
    """codex #1030 r11: the card sent G for a member rewritten from covered F; edited back to F before the Yes, the
    coverage still records G (what was sent), so G is never sent again."""
    lead, members = _handed_by_yes(led, world, monkeypatch)
    member = members[0]
    covered = acct.get(member, path=world.register_path)["what"]
    _reopen(world, member, what=REWRITE)
    FakeCli(monkeypatch, _afresh)
    pipeline.file_register(led, world, now=NOW + 300)
    card = _offers(world)[-1]
    acct._set(member, world.register_path, what=covered)               # edited back before the Yes
    world.answers[world.find(card)] = ("resumed", 1)
    assert pipeline.apply_register_answers(led, world) == []
    assert len(_dispatched(world)) == 2
    sent = pipeline._fp({**acct.get(member, path=world.register_path), "what": REWRITE})
    assert sent in led.coverage()[member]["fps"]
    monkeypatch.delenv("POSTCALL_OFFER_GROUPS")
    _reopen(world, member, what=REWRITE)
    for n in range(2, 5):
        world.answers.update({world.find(o): ("resumed", 1) for o in _offers(world)})
        _sweep(led, world, NOW + 300 * n)
    assert len(_dispatched(world)) == 2


def _new_rows(cli):
    import json
    return json.loads(cli.prompts[-1].split("PROMISES:\n", 1)[1])["new"]
