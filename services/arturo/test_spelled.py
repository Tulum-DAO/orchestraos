"""A name the caller spells after saying it wins wherever Arturo writes it (call native-0471b8d5e301, 2026-12-08: heard
"Dana Marrow", spelled "M O R R O W")."""
import json

from services.arturo import endcall, spelled

LINE = "And then finally, I've got a meeting with Dana Marrow, M O R R O W"


def test_the_spelling_replaces_the_heard_name():
    assert spelled.fixes(LINE) == {"Marrow": "Morrow"}
    assert spelled.fixes("Marrow M-O-R-R-O-W.") == {"Marrow": "Morrow"}
    assert spelled.apply("Prep the meeting with Dana Marrow; marrow wants URLs", {"Marrow": "Morrow"}) == \
        "Prep the meeting with Dana Morrow; Morrow wants URLs"


def test_a_run_with_no_near_word_changes_nothing():
    for text in ("call me on the A B C line", "my name is Ada, A D A", "the code is X Y Z 4", "a b"):
        assert spelled.fixes(text) == {}, text


def test_tool_args_and_the_gm_note_carry_the_spelling():
    found = spelled.fixes(LINE)
    args = {"note": "Meeting with Dana Marrow at 11", "n": 3, "session_name": "marrow", "to_agent": "Marrow",
            "task": ["call Marrow"]}
    assert spelled.apply_args(args, found) == {"note": "Meeting with Dana Morrow at 11", "n": 3, "session_name": "marrow",
                                               "to_agent": "Marrow", "task": ["call Morrow"]}
    turns = [{"role": "user", "text": LINE}, {"role": "arturo", "text": "Got it, Dana Marrow at eleven."}]
    fixed = spelled.apply_turns(turns)
    assert fixed[1]["text"] == "Got it, Dana Morrow at eleven." and "Morrow" in fixed[0]["text"]
    assert "Morrow" in endcall.build_full_transcript(fixed)


def test_native_tool_args_get_the_spelling(tmp_path):
    from services.arturo.native.tests.test_native import _fleet, _tools
    seen = {}
    t, _ = _tools(tmp_path, reply=lambda n, a: seen.update(a) or "Noted and saved")
    t.spellings_fn = lambda conv: {"Marrow": "Morrow"}
    t.execute(_fleet(t), "c1", "remember_note", json.dumps({"note": "Meeting with Dana Marrow tomorrow"}))
    assert seen.get("note") == "Meeting with Dana Morrow tomorrow", seen


def test_urls_paths_and_emails_are_never_rewritten():
    found = {"Marrow": "Morrow"}
    for text in ("see https://marrow.example/api", "Use /srv/marrow/config.json", "mail marrow@example.io",
                 "the marrow.example site", "seat dev-marrow", "MARROW_KEY"):
        assert spelled.apply(text, found) == text, text
    assert spelled.apply('Call Marrow, then "Marrow." and Marrow\'s notes (marrow)', found) == \
        'Call Morrow, then "Morrow." and Morrow\'s notes (Morrow)'
