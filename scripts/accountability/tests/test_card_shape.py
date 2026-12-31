"""Offer-first card shape shared by every source (gm contract v2 #5)."""
from accountability import card_shape

TZ = "America/Cancun"

ROW = {"id": "obl_1", "person": "Osman Khan", "what": "draft the API documentation",
       "direction": "promised", "by_when": "2026-12-02", "owning_agent": "gm",
       "offer": "want an agent to draft the API docs by Tue?"}
EVIDENCE = [
    {"source": "postcall", "ts": 1764532800, "excerpt": "I'll work on the API documentation",
     "sender": "Osman Khan", "label": "Call"},
    {"source": "intake:whatsapp", "ts": 1764540000, "excerpt": "any update on the API docs?",
     "sender": "Osman Khan", "label": "Client message"},
]


def test_push_title_is_the_offer():
    c = card_shape.offer_card(ROW, EVIDENCE, decide_by="tomorrow 12:00", tz=TZ)
    assert c["question"] == "Osman Khan: want an agent to draft the API docs by Tue?"


def test_summary_starts_with_mandated_line_then_obligation_then_evidence():
    s = card_shape.offer_card(ROW, EVIDENCE, decide_by="tomorrow 12:00", tz=TZ)["summary"]
    assert s.startswith("Decide by: tomorrow 12:00 · If no answer:")
    assert "You promised: draft the API documentation (by 2026-12-02)" in s
    assert "I'll work on the API documentation" in s
    assert "any update on the API docs?" in s
    assert s.index("You promised") < s.index("I'll work on the API documentation")
    assert "WhatsApp" in s and "Call" in s


def test_yes_no_options():
    c = card_shape.offer_card(ROW, EVIDENCE, decide_by="x", tz=TZ)
    assert c["options"] == ["Yes", "Not now"]
    assert not any("," in o for o in c["options"])  # approval.py splits --options on commas


def test_asked_direction_wording():
    row = dict(ROW, direction="asked")
    s = card_shape.offer_card(row, EVIDENCE, decide_by="x", tz=TZ)["summary"]
    assert "You were asked: draft the API documentation" in s


def test_conversation_block_caps_text():
    item = {"sender": "A", "source": "intake:imessage", "ts": 1764532800, "label": "Work",
            "text": "word " * 400}
    b = card_shape.conversation_block(item, tz=TZ)
    assert "iMessage" in b and b.count("word") < 120 and b.rstrip().endswith("”")


def test_result_card_carries_work_and_reply_offer():
    c = card_shape.result_card(ROW, summary="Draft API docs: 6 endpoints, auth section",
                               link="docs/api.md", reply_text="Sent you the API docs draft.",
                               reply_channel="WhatsApp", decide_by="x")
    assert c["question"].startswith("Done: draft the API documentation")
    assert "docs/api.md" in c["summary"]
    assert "Reply to Osman Khan on WhatsApp" in c["summary"]
    assert "Sent you the API docs draft." in c["summary"]


def test_result_card_options_follow_the_send_path():
    manual = card_shape.result_card(ROW, summary="s", reply_text="hi", reply_channel="WhatsApp",
                                    decide_by="x")
    assert manual["options"] == ["I sent it to Osman", "Change the reply", "Not now"]
    assert "copy it and send it yourself" in manual["summary"]
    armed = card_shape.result_card(ROW, summary="s", reply_text="hi", reply_channel="WhatsApp",
                                   decide_by="x", send_armed=True)
    assert armed["options"] == ["Send this reply", "Edit", "Not now"]
    no_reply = card_shape.result_card(ROW, summary="s", decide_by="x")
    assert no_reply["options"] == ["Looks good", "Needs changes"]
    for c in (manual, armed, no_reply):
        assert not any("," in o for o in c["options"])


def test_armed_reply_card_opens_with_the_exact_signed_text():
    # #763: a card filed with --send-payload must OPEN with "Reply: <payload text>" then a blank
    # line (or end), so what Shaw reads first is exactly what gets signed; anything else exit 2.
    text = "Sent you the API docs draft.\nShout if anything is off."
    armed = card_shape.result_card(ROW, summary="s", link="docs/api.md", reply_text=text,
                                   reply_channel="WhatsApp", decide_by="x", send_armed=True)
    head, sep, rest = armed["summary"].partition(f"Reply: {text}")
    assert head == "" and sep
    assert rest == "" or rest.startswith("\n\n")
    assert rest.count(text) == 0  # the text appears once, at the top
    assert "Decide by: x" in rest and "docs/api.md" in rest
    assert "Reply to Osman Khan on WhatsApp" in rest


def test_manual_reply_card_still_opens_with_decide_by():
    manual = card_shape.result_card(ROW, summary="s", reply_text="hi", reply_channel="WhatsApp",
                                    decide_by="x")
    assert manual["summary"].startswith("Decide by: x")


def test_result_card_has_no_dead_end_got_it():
    # Shaw 2026-12-01: "Got it is not a viable option... these should be dynamic".
    manual = card_shape.result_card(ROW, summary="s", reply_text="hi", reply_channel="WhatsApp",
                                    decide_by="x")
    assert "Got it" not in manual["options"]
    assert manual["options"][0] == "I sent it to Osman"


def test_result_card_takes_work_specific_options():
    opts = ["I sent it to Osman", "Make the reply shorter", "Put the list on a page", "Not now"]
    c = card_shape.result_card(ROW, summary="s", reply_text="hi", decide_by="x", options=opts)
    assert c["options"] == opts


def test_result_card_options_are_sanitised_for_approval_py():
    c = card_shape.result_card(ROW, summary="s", decide_by="x",
                               options=["Shorter, please", "shorter please", "x" * 80, "A", "B", "C"])
    assert all("," not in o and len(o) <= 40 for o in c["options"])
    assert len(c["options"]) <= 4
    assert len({o.lower() for o in c["options"]}) == len(c["options"])


def test_result_card_hides_server_paths_shaw_cannot_open():
    local = card_shape.result_card(ROW, summary="s", link="/srv/agent/x/report.md", decide_by="x")
    assert "/srv/agent" not in local["summary"]
    web = card_shape.result_card(ROW, summary="s", link="https://example.netlify.app", decide_by="x")
    assert "Where: https://example.netlify.app" in web["summary"]


def test_armed_card_keeps_send_first_with_caller_options():
    c = card_shape.result_card(ROW, summary="s", reply_text="hi", decide_by="x", send_armed=True,
                               options=["Make the reply shorter", "Not now"])
    assert c["options"][0] == "Send this reply"


def test_a_title_never_shows_an_empty_name_slot():
    for nameless in (".", "", None, " - ", "someone", "someone you mentioned"):
        row = dict(ROW, person=nameless, offer="want an agent to research scooter rentals today")
        q = card_shape.offer_card(row, [], decide_by="tomorrow 12:00", tz=TZ)["question"]
        assert q == "Want an agent to research scooter rentals today?", repr(nameless)
        r = card_shape.reminder_card(dict(row, direction="asked"), [], decide_by="x", tz=TZ)["question"]
        assert "(for someone)" in r and " .)" not in r
    assert card_shape.person_label("Zoë") == "Zoë"
