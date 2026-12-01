"""Offer first (Shaw on apr_942d75a7, 12-01: "I want to receive a push notification for a proactive
suggestion that my agents can do to take things off my plate ... I told Osman I would work on API
documentation. So I'd expect a card shortly after that call that offers to do that for me." gm
msg_30317e12: the push title IS the offer; Q1 = "Let agents start these now?"; each offer names the
owning agent, what it delivers and by when; sending always stays Shaw's)."""
from postcall import card
from postcall.deadlines import Due

TZ, LABEL = "America/Cancun", "Local"
CALL_START, CALL_END = "2026-11-24T19:00:00Z", "2026-11-24T19:10:00Z"


def _item(key, owner="shaw", due=Due("2026-11-27T17:00:00-05:00", "by Friday"), **kw):
    base = dict(key=key, owner=owner, text=f"Do {key}", counterpart="Osman", due=due,
                quote=f"quote for {key}", citation=f"pocket:r1@02:{key[-1]}0", trust="verified")
    base.update(kw)
    return card.CardItem(**base)


def _build(items, title="Osman API call"):
    return card.build(title=title, items=items, tz=TZ, tz_label=LABEL, call_start=CALL_START,
                      call_end=CALL_END, participants=["Osman"])


DOCS = dict(seat="pm-intentmagic", agent_work="Draft the intent signals API documentation")


def test_push_title_is_the_first_offer_with_the_owning_agent():
    page, = _build([_item("a1", **DOCS)])
    assert page.title == "Osman API call: want pm-intentmagic to draft the intent signals API documentation?"


def test_push_title_counts_further_offers():
    page, = _build([_item("a1", **DOCS), _item("a2", seat="gm", agent_work="Prepare a walkthrough agenda"),
                    _item("a3", seat="gm", agent_work="Draft a spec")])
    assert page.title.endswith("draft the intent signals API documentation (+2 more)?")


def test_without_any_offer_the_title_stays_a_tracking_list():
    page, = _build([_item("a1")])
    assert page.title == "Osman API call: 1 items to track"


def test_q1_asks_to_let_agents_start_when_there_are_offers():
    q1 = _build([_item("a1", **DOCS)])[0].questions[0]
    assert q1["prompt"] == "Let agents start these now?"
    assert [o["label"] for o in q1["menu"]["options"]] == [
        "Yes, start every offer and track the rest (⚠ items need your own answer)",
        "Pick per item (unanswered = nothing happens)", "Drop all"]


def test_offers_come_first_and_name_agent_deliverable_and_when():
    page, = _build([_item("t1", owner="participant", chase_date="2026-11-26T10:00:00-05:00"),
                    _item("a0"), _item("a1", **DOCS)])
    assert [f["key"] for f in page.frozen] == ["a1", "a0", "t1"]
    label = page.questions[1]["menu"]["options"][0]["label"]
    assert label == ("Yes: pm-intentmagic drafts the intent signals API documentation, "
                     "back to you by Fri 27 Nov 15:00 Local; you send it (suggested)")
    assert page.frozen[0]["options"][0] == {"action": "assign", "seat": "pm-intentmagic",
                                           "agent_work": "Draft the intent signals API documentation"}


def test_offer_without_a_due_promises_a_short_turnaround():
    page, = _build([_item("a1", due=Due(None, "none stated"), **DOCS)])
    assert page.questions[1]["menu"]["options"][0]["label"].startswith(
        "Yes: pm-intentmagic drafts the intent signals API documentation, back to you within 2 hours")


def test_gm_routed_offer_says_gm_finds_the_owner():
    page, = _build([_item("a1", seat="gm", agent_work="Draft the API docs", route=True)])
    assert page.title == "Osman API call: want an agent to draft the API docs?"
    assert page.questions[1]["menu"]["options"][0]["label"].startswith(
        "Yes: gm routes it to the owning agent, who drafts the API docs, back to you by")


def test_offer_prompt_leads_with_the_offer():
    page, = _build([_item("a1", **DOCS)])
    assert page.questions[1]["prompt"].startswith("Offer: pm-intentmagic can draft the intent signals API "
                                                  "documentation · for: Do a1 · Osman · Due: ")


def test_a_promised_deliverable_leads_over_meeting_prep():
    """Shaw's own example: the API docs he promised Osman, not the walkthrough agenda, is the push."""
    agenda = _item("a1", seat="gm", agent_work="Prepare a walkthrough agenda", route=True, operation="schedule",
                   due=Due("2026-11-25T12:00:00-05:00", "tomorrow"))
    docs = _item("a2", seat="gm", agent_work="Draft the intent signals API documentation", route=True,
                 operation="send", due=Due("2026-11-25T20:00:00-05:00", "tonight or tomorrow"))
    page, = _build([agenda, docs])
    assert page.title == "Osman API call: want an agent to draft the intent signals API documentation (+1 more)?"
    assert [f["key"] for f in page.frozen] == ["a2", "a1"]


def test_push_title_keeps_the_offer_short():
    long = ("Draft the intent signals API documentation (endpoints, CSV format, intensity tiers, rate limits) "
            "for Shaw to review")
    page, = _build([_item("a1", seat="gm", agent_work=long, route=True)])
    assert page.title == "Osman API call: want an agent to draft the intent signals API documentation?"
