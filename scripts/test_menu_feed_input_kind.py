"""Every menu row served to a client carries input_kind on EVERY option, flat and per part, from the one
classifier the chat card's pending_menu uses (stamp_input_kinds). gm msg_a4b5df12 (12-14): the approvals
feed served parts[] options with no input_kind (the app reads that as "direct") and the flat options as
"direct" (menu_parse's default), so "Type something." and "Chat about this" rendered as pickable options on
the approvals page while the chat card showed a text box; the page's answer then got a 422."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import watch_gateway as G

# The live card's menu (intentmagic-health-page, apr_690a0de7), as the bridge stored it: no input_kind anywhere.
HEALTH = {"question": "Which use cases?", "multipart": True, "part_count": 2, "walk_complete": True,
          "options": [{"n": "1", "label": "All 5 recommended", "detail": "d"}, {"n": "2", "label": "The 5 + Senior"},
                      {"n": "3", "label": "Just the top 3"}, {"n": "4", "label": "Type something."},
                      {"n": "5", "label": "Chat about this"}],
          "parts": [{"index": 0, "question": "Which use cases?", "select": "single", "has_free_text": True,
                     "options": [{"n": "1", "label": "All 5 recommended"}, {"n": "2", "label": "The 5 + Senior"},
                                 {"n": "3", "label": "Just the top 3"}, {"n": "4", "label": "Type something."},
                                 {"n": "5", "label": "Chat about this"}]},
                    {"index": 1, "question": "Layout?", "select": "multi", "has_free_text": True,
                     "options": [{"n": "1", "label": "Card grid"}, {"n": "2", "label": "Tabbed strip"},
                                 {"n": "3", "label": "Type something."}, {"n": "4", "label": "Chat about this"}]}]}
WANT = {"All 5 recommended": "direct", "The 5 + Senior": "direct", "Just the top 3": "direct", "Card grid": "direct",
        "Tabbed strip": "direct", "Type something.": "free_text", "Chat about this": "chat"}


class _Req:
    headers = {"Authorization": "Bearer t"}
    query = {}


def _served(menu):
    row = {"id": "apr_1", "kind": "menu", "menu": json.dumps(menu), "options": json.dumps(["a"])}
    out = {**row, "menu": G._menu(row)}                       # what _pending_rows / the detail route build
    return G.gate_menu_rows_for_client([out], _Req())[0]["menu"]


def test_every_option_flat_and_per_part_carries_the_chat_classifier_kind():
    m = _served(HEALTH)
    for o in m["options"] + [o for p in m["parts"] for o in p["options"]]:
        assert o["input_kind"] == WANT[o["label"]], o


def test_served_kinds_equal_the_chat_cards_stamp():
    chat = G.stamp_input_kinds(json.loads(json.dumps(HEALTH)))
    served = _served(HEALTH)
    kinds = lambda m: [[o["input_kind"] for o in p["options"]] for p in m["parts"]] + [[o["input_kind"] for o in m["options"]]]
    assert kinds(served) == kinds(chat)


def test_a_producers_own_words_kind_is_never_downgraded():
    """approval.py stamps free_text on its own write-in row; a label the classifier does not know keeps it."""
    m = json.loads(json.dumps(HEALTH))
    m["options"][2] = {"n": "3", "label": "Describe the plan", "input_kind": "free_text"}
    m["parts"][0]["options"][2] = {"n": "3", "label": "Describe the plan", "input_kind": "free_text"}
    s = _served(m)
    assert s["options"][2]["input_kind"] == "free_text" and s["parts"][0]["options"][2]["input_kind"] == "free_text"


@pytest.mark.parametrize("row", [
    {"id": "apr_2", "kind": "approval", "menu": None},
    {"id": "apr_3", "kind": "menu", "menu": "not json"},
    {"id": "apr_4", "kind": "menu", "menu": {"question": "q", "parts": "bad", "options": ["x", 3, None]}},
])
def test_rows_without_a_usable_menu_pass_through(row):
    out = G.gate_menu_rows_for_client([dict(row)], _Req())[0]
    assert out["id"] == row["id"]


def test_a_permission_prompt_keeps_its_direct_answers():
    row = {"id": "perm_1", "kind": "permission",
           "menu": {"question": "Allow?", "options": [{"n": "1", "label": "Yes", "input_kind": "direct"},
                                                      {"n": "2", "label": "Other", "input_kind": "direct"}]}}
    out = G.gate_menu_rows_for_client([row], _Req())[0]["menu"]
    assert [o["input_kind"] for o in out["options"]] == ["direct", "direct"]
