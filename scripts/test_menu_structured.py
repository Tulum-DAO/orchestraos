"""Menu cards from the agent's real question (gm msg_58acf8fd, Shaw's card apr_427e8939, defect card apr_5504545f).

An AskUserQuestion with previews draws a preview box beside its options. The scrape glued that box onto every label
("One page, two sections       ┌────┐"), cut the question at the pane's width, dropped descriptions and lost the
previews. Now: the parser cuts the box off (fallback), and the bridge lays the agent's own tool_use input on the card
(menu_structured.overlay): full question, clean labels, descriptions, previews, Recommended as a flag. Option digits,
the CLI's own rows and the pane's question (question_visible, for every live check) are unchanged.
"""
import importlib.util
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import menu_answer_evidence as E  # noqa: E402
import menu_structured as S  # noqa: E402

_spec = importlib.util.spec_from_file_location("agent_status_for_structured", os.path.join(_HERE, "agent-status.py"))
_AS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_AS)

BOX = "─" * 30
PANE = f"""
 ☐ Page plan

Should the health page be one page or two, given the biggest market is clinical research?

❯ 1. One page, two sections       ┌{BOX}┐
     (Recommended)                │ /health                        │
  2. Two separate pages           ├── ✂ ── 6 lines hidden ─────────┤
  3. One page now, split later    └{BOX}┘
  4. Type something.
{"─" * 80}
  5. Chat about this

Enter to select · ↑/↓ to navigate · n to add notes · Esc to cancel
""".splitlines()

FULL = ("A partner floated making clinical research its own page. The standing go-ahead was ONE page with a Health "
        "section. Should the health page be one page or two, given the biggest market is clinical research?")
ASKED = [{
    "question": FULL, "header": "Page plan", "multiSelect": False,
    "options": [
        {"label": "One page, two sections (Recommended)", "description": "Health and clinical research share /health.",
         "preview": "/health\n  # Health\n  # Clinical research"},
        {"label": "Two separate pages", "description": "A /clinical-research page of its own.",
         "preview": "/health\n/clinical-research"},
        {"label": "One page now, split later", "description": "Ship one page; split when traffic says so."},
    ],
}]


def _menu():
    return _AS.parse_pending_menu(PANE)


def test_the_parser_cuts_a_preview_box_off_labels_and_details():
    m = _menu()
    labels = [o["label"] for o in m["options"]]
    assert labels[:3] == ["One page, two sections", "Two separate pages", "One page now, split later"], labels
    assert all("│" not in o.get("label", "") + o.get("detail", "") for o in m["options"])
    assert all("┌" not in o.get("label", "") and "lines hidden" not in o.get("label", "") for o in m["options"])
    assert m["options"][0].get("detail") == "(Recommended)"
    assert [o["n"] for o in m["options"]][:5] == ["1", "2", "3", "4", "5"]
    assert _AS._strip_side_pane("A │ B") == "A │ B"           # one space before a bar is words, not a box


def test_overlay_puts_the_agents_words_on_the_card_and_keeps_digits_and_the_panes_question():
    m = _menu()
    pane_q = m["question"]
    assert S.overlay(m, ASKED) is True
    o = m["options"]
    assert m["question"] == FULL and m["question_visible"] == pane_q
    assert o[0]["label"] == "One page, two sections" and o[0]["recommended"] is True
    assert o[0]["detail"] == "Health and clinical research share /health."
    assert o[0]["preview"].startswith("/health") and o[1]["preview"] == "/health\n/clinical-research"
    assert "preview" not in o[2] and "recommended" not in o[1]
    assert o[0]["screen_label"] == "One page, two sections"
    assert [x["n"] for x in o] == [x["n"] for x in _menu()["options"]]                # digits unchanged
    assert o[3]["label"] == _menu()["options"][3]["label"]                            # the CLI's own row untouched
    assert m["parts"][0]["tab_label"] == "Page plan" and m["parts"][0]["options"][0]["preview"]
    assert m["structured"] is True


def test_overlay_refuses_options_that_are_not_the_agents():
    m = _menu()
    other = [dict(ASKED[0], options=[{"label": "Something else"}, {"label": "Two separate pages"}])]
    assert S.overlay(m, other) is False
    assert m["options"][0]["label"] == "One page, two sections" and "structured" not in m
    shown = _menu()
    assert S.overlay(shown, [dict(ASKED[0], question="An unrelated question entirely")]) is True
    assert shown["question"] == _menu()["question"] and "question_visible" not in shown   # never a foreign question


def _log(tmp_path, *records):
    d = tmp_path / "proj"
    d.mkdir(exist_ok=True)
    p = d / "sess-12345678.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in records))
    return str(tmp_path)


ASK = {"type": "assistant", "message": {"content": [
    {"type": "tool_use", "id": "toolu_A", "name": "AskUserQuestion", "input": {"questions": ASKED}}]}}
RESULT = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_A", "content": "x"}]}}


def test_pending_ask_reads_the_waiting_question_by_its_tool_use_id(tmp_path):
    projects = _log(tmp_path, ASK)
    assert E.pending_ask("sess-12345678", "toolu_A", projects) == ASKED
    assert E.pending_ask("sess-12345678", "toolu_B", projects) is None
    assert E.pending_ask("sess-12345678", None, projects) is None
    projects = _log(tmp_path, ASK, RESULT)
    assert E.pending_ask("sess-12345678", "toolu_A", projects) is None              # answered: no card source


def test_the_bridge_overlays_by_the_proven_instance_and_falls_back_to_the_whole_pane_question(monkeypatch, tmp_path):
    import card_provenance
    import menu_bridge as M
    projects = _log(tmp_path, ASK)
    monkeypatch.setattr(E, "CLAUDE_PROJECTS", projects)
    monkeypatch.setattr(card_provenance, "source_identity", lambda s: {"provider_session_id": "sess-12345678"})
    cap = _menu()
    payload = dict(cap, instance="toolu_A", parts=[dict(p) for p in cap["parts"]])
    assert M._overlay_structured("seat-a", cap, payload) is True
    assert payload["question"] == FULL and payload["options"][0]["recommended"] is True
    # no instance: the scrape stays; a question cut at the card cap shows the whole pane question
    long_q = "Q " * 150
    cap2 = dict(_menu(), question=long_q[:200] + "…", question_partial=True, question_full=long_q)
    payload2 = dict(cap2)
    assert M._overlay_structured("seat-a", cap2, payload2) is False
    assert payload2["question"] == long_q and payload2["question_visible"] == long_q[:200] + "…"


ASKED2 = [
    {"question": "Which page layout do you want for the health section of the site this quarter?", "header": "Layout",
     "multiSelect": False, "options": [{"label": "One page", "description": "All on /health.", "preview": "/health"},
                                       {"label": "Two pages", "description": "Split by audience."}]},
    {"question": "Which audiences should the health section speak to first, in order of priority?", "header": "Audience",
     "multiSelect": True, "options": [{"label": "Clinics", "description": "Outpatient clinics."},
                                      {"label": "Researchers", "description": "Clinical research teams."}]},
]
ASK2 = {"type": "assistant", "message": {"content": [
    {"type": "tool_use", "id": "toolu_M", "name": "AskUserQuestion", "input": {"questions": ASKED2}}]}}


def _walked():
    """What a walk of the two-part menu stores: the pane's words (a cut question, labels, no descriptions)."""
    def part(i, q, labels, select):
        return {"index": i, "tab_label": None, "question": q, "select": select, "has_free_text": True,
                "options": [{"n": str(j + 1), "label": lb, "input_kind": "direct"} for j, lb in enumerate(labels)]
                + [{"n": str(len(labels) + 1), "label": "Type something.", "input_kind": "free_text"}]}
    return {"walk_complete": True, "part_count": 2, "parts": [
        part(0, "Which page layout do you want for the health section…", ["One page", "Two pages"], "single"),
        part(1, "Which audiences should the health section speak to first…", ["Clinics", "Researchers"], "multi")]}


def test_a_multi_part_card_is_matched_by_its_parts_and_a_walk_never_undoes_the_overlay(monkeypatch, tmp_path):
    import card_provenance
    from approval_schema import ApprovalStore
    projects = _log(tmp_path, ASK2)
    assert E.pending_ask_for_parts("sess-12345678", [p["question"] for p in _walked()["parts"]], projects) == ASKED2
    assert E.pending_ask_for_parts("sess-12345678", ["Which page layout do you want for the health section…"],
                                   projects) is None                      # one part is not this two-question ask
    monkeypatch.setattr(E, "CLAUDE_PROJECTS", projects)
    monkeypatch.setattr(card_provenance, "source_identity", lambda s: {"provider_session_id": "sess-12345678"})
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    store = ApprovalStore(str(tmp_path / "tasks.db"))
    store.migrate()
    w = _walked()
    menu = {"question": w["parts"][0]["question"], "options": w["parts"][0]["options"], "multipart": True,
            "part_count": 2, "needs_hydration": True, "parts": [w["parts"][0]]}
    rid = store.create(from_agent="seat-a", question=menu["question"], worker_kind="pane", kind="menu", menu=menu,
                       options=["One page", "Two pages", "Type something."], op_key="menu:seat-a:abc",
                       origin="menu_bridge")
    assert store.hydrate_menu("seat-a", _walked()) == 1
    got = json.loads(store.get(rid)["menu"]) if isinstance(store.get(rid)["menu"], str) else store.get(rid)["menu"]
    p0, p1 = got["parts"]
    assert p0["question"] == ASKED2[0]["question"] and p0["question_visible"].endswith("…")
    assert p0["options"][0]["detail"] == "All on /health." and p0["options"][0]["preview"] == "/health"
    assert p1["tab_label"] == "Audience" and p1["options"][1]["detail"] == "Clinical research teams."
    assert p1["select"] == "multi" and [o["n"] for o in p1["options"]] == ["1", "2", "3"]
    assert got["options"][0]["detail"] == "All on /health." and got["structured"] is True


def test_hydrate_menu_stamps_input_kind_on_an_unstamped_walk_and_leaves_the_walk_alone(monkeypatch, tmp_path):
    """Fenced review r2 on #942: a walk's parts arrive without input_kind; the stored card must carry it."""
    import copy
    import card_provenance
    from approval_schema import ApprovalStore
    monkeypatch.setattr(E, "CLAUDE_PROJECTS", _log(tmp_path, ASK2))
    monkeypatch.setattr(card_provenance, "source_identity", lambda s: {"provider_session_id": "sess-12345678"})
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    store = ApprovalStore(str(tmp_path / "tasks.db"))
    store.migrate()
    walked = _walked()
    for p in walked["parts"]:
        for o in p["options"]:
            o.pop("input_kind", None)
    before = copy.deepcopy(walked)
    w0 = walked["parts"][0]
    rid = store.create(from_agent="seat-a", question=w0["question"], worker_kind="pane", kind="menu",
                       menu={"question": w0["question"], "options": w0["options"], "multipart": True, "part_count": 2,
                             "needs_hydration": True, "parts": [w0]},
                       options=["One page", "Two pages", "Type something."], op_key="menu:seat-a:def",
                       origin="menu_bridge")
    assert store.hydrate_menu("seat-a", walked) == 1
    assert walked == before
    got = store.get(rid)["menu"]
    got = json.loads(got) if isinstance(got, str) else got
    kinds = [[o.get("input_kind") for o in p["options"]] for p in got["parts"]]
    assert kinds[0] == ["direct", "direct", "free_text"], kinds
    assert all(k for ks in kinds for k in ks), kinds
    # no log at all: the overlay does not take, and the walk is still untouched while the card is stamped
    monkeypatch.setattr(E, "CLAUDE_PROJECTS", str(tmp_path / "none"))
    walked2 = _walked()
    for p in walked2["parts"]:
        for o in p["options"]:
            o.pop("input_kind", None)
    before2 = copy.deepcopy(walked2)
    rid2 = store.create(from_agent="seat-b", question=w0["question"], worker_kind="pane", kind="menu",
                        menu={"question": w0["question"], "options": [dict(o) for o in w0["options"]],
                              "multipart": True, "part_count": 2, "needs_hydration": True, "parts": [dict(w0)]},
                        options=["One page", "Two pages", "Type something."], op_key="menu:seat-b:ghi",
                        origin="menu_bridge")
    assert store.hydrate_menu("seat-b", walked2) == 1
    assert walked2 == before2
    got2 = store.get(rid2)["menu"]
    got2 = json.loads(got2) if isinstance(got2, str) else got2
    assert "structured" not in got2 and all(o.get("input_kind") for p in got2["parts"] for o in p["options"])


def test_the_bridge_never_rewrites_the_walk_the_gateway_hands_to_hydrate_menu(monkeypatch, tmp_path):
    """Fenced review r1: bridge_one put the walk's own part dicts on the payload, the overlay rewrote them in place,
    and the gateway then gave that same walk to hydrate_menu as the pane's words."""
    import copy
    import card_provenance
    import menu_bridge as M
    from approval_schema import ApprovalStore
    monkeypatch.setattr(E, "CLAUDE_PROJECTS", _log(tmp_path, ASK2))
    monkeypatch.setattr(card_provenance, "source_identity", lambda s: {"provider_session_id": "sess-12345678"})
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    store = ApprovalStore(str(tmp_path / "tasks.db"))
    store.migrate()
    walked = _walked()
    before = copy.deepcopy(walked)
    w0 = walked["parts"][0]
    cap = {"kind": "options", "question": w0["question"], "options": [dict(o) for o in w0["options"]],
           "selected_n": "1", "chrome": "askuserquestion", "captured_at": 1.0, "multipart": True, "part_count": 2,
           "part_index": 0, "parts": [dict(w0)], "walk_complete": False}
    rid = M.bridge_one(store, "seat-a", cap, 0.0, 10.0, "idle", debounce_s=0.0, walk_fn=lambda _s: walked,
                       reread_fn=lambda _s: cap, store_but_mark=False)
    assert rid is not None
    assert walked == before                                  # the gateway's walk is still the pane's words
    got = store.get(rid)["menu"]
    got = json.loads(got) if isinstance(got, str) else got
    assert got["parts"][1]["options"][0]["detail"] == "Outpatient clinics."


def test_a_hard_broken_word_on_the_pane_keeps_the_panes_question():
    """The answer path collapses whitespace but never removes it: "ab cd" on screen is not inside "abcd"."""
    m = _menu()
    m["question"] = "Should the health page be one page or tw o, given the biggest market is clinical research?"
    m["parts"][0]["question"] = m["question"]
    S.overlay(m, ASKED)
    assert m["question"].endswith("tw o, given the biggest market is clinical research?")
    assert "question_visible" not in m
