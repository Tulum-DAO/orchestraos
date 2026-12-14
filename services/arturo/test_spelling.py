# test_spelling.py — the spelling lexicon (services/arturo/spelling.py): exact heard forms, the guarded fuzzy match, the
# harvest, the locked writer and the reload. Synthetic names only.
import json
import os

import pytest

from services.arturo import spelling

ENTRIES = [{"term": "Quelbrix", "heard": ["Kwel Bricks"]}, {"term": "ZorTek", "heard": []}]


ENTRIES = ENTRIES + [{"term": "Mariner", "heard": []}]


def fix(text, entries=ENTRIES):
    return spelling.apply(text, entries)


# ---- exact forms ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,want", [
    ("we use Kwel Bricks daily", "we use Quelbrix daily"),
    ("we use kwel bricks daily", "we use Quelbrix daily"),           # any case
    ("we use Kwel-Bricks daily", "we use Quelbrix daily"),           # hyphen between the words
    ("we use Kwel   Bricks daily", "we use Quelbrix daily"),         # extra spaces
    ("Quel Brix it is", "Quelbrix it is"),                           # the term split in two
    ("I said zortek", "I said ZorTek"),                              # a CamelCase term re-cased
    ("Zor Tek and Zor-Tek", "ZorTek and ZorTek"),
    ("KWEL BRICKS!", "QUELBRIX!"),                                   # an all-caps line stays all caps
    ("Kwel Bricks's plan", "Quelbrix's plan"),                       # the possessive stays
])
def test_known_forms_are_fixed(text, want):
    assert fix(text) == want


@pytest.mark.parametrize("text", [
    "Quelbrix is right already",
    "the KwelBricksHub page",                                        # never inside a longer word
    "Kwel, Bricks",                                                  # never across punctuation
    "",
])
def test_nothing_else_changes(text):
    assert fix(text) == text


def test_a_plain_word_term_is_never_capitalised_by_itself():
    assert fix("the orchestra played", [{"term": "Orchestra", "heard": []}]) == "the orchestra played"


# ---- fuzzy (display budget) -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,want", [
    ("then Quell Brix again", "then Quelbrix again"),                # a NEW two-word variant, 1 edit
    ("then QuelBrik again", "then Quelbrix again"),                  # one word, 1 edit, term of 8 letters
    ("then QeulBrix again", "then Quelbrix again"),                  # adjacent swap counts as 1
    ("so. Then QuellBrix again", "so. Then Quelbrix again"),         # a sentence start with an inner capital
    ("Quell Brix is it", "Quelbrix is it"),                          # every word capitalised, even at a sentence start
    ("we met MariNor today", "we met Mariner today"),
])
def test_a_new_variant_one_edit_away_is_fixed(text, want):
    assert fix(text) == want


@pytest.mark.parametrize("text,entries", [
    ("Qual Brax", ENTRIES),                                          # 2 edits: only a harvested form fixes it
    ("what's up with it", [{"term": "WhatsUpp", "heard": []}]),     # a contraction is never a name
    ("we notify them", [{"term": "Notefly", "heard": []}]),          # one word 2 edits away
    ("the Codes were Coded", [{"term": "Codez", "heard": []}]),      # short term: no one-word fuzzy
    ("the marines arrived", [{"term": "Mariner", "heard": []}]),     # a lower-case word is not a name
    ("Marines arrived.", [{"term": "Mariner", "heard": []}]),        # nor a capital that only starts the sentence
    ("then the Marines arrived", [{"term": "Mariner", "heard": []}]),  # nor a capitalised ordinary word
    ("we met Marinor today", [{"term": "Mariner", "heard": []}]),    # one word needs a capital inside it
    ("please let us in", [{"term": "LetUs", "heard": []}]),          # a split term re-joins only as a name
    ("THE MARINES ARRIVED", [{"term": "Mariner", "heard": []}]),     # all caps is no evidence of a name
    ("the quell brix team", ENTRIES),                                # two words, not both capitalised
    ("an orchestral piece", [{"term": "Orchestra", "heard": []}]),   # an inflection, not a mis-hearing
    ("the Quel B R I X", ENTRIES),                                   # spelled-out letters
    ("zor te k and Quel B Rix", ENTRIES),                            # ... even when they spell an exact form
    ("see foo_zortek_bar and a/zortek", ENTRIES),                    # never part of an identifier
    ("mail me at zortek.example", ENTRIES),                          # or a dotted name
    ("to Quelbrixes", ENTRIES),                                      # the term extended
    ("the Bricks of Quel", ENTRIES),                                 # wrong order
])
def test_the_guards_hold(text, entries):
    assert fix(text, entries) == text


def test_a_short_term_gets_exact_forms_only(tmp_path):
    e = [{"term": "Vex", "heard": ["Vecks"]}]
    assert fix("call Vecks now", e) == "call Vex now"
    assert fix("call Veks now", e) == "call Veks now"
    entry, added = spelling.save_entry(spelling.path_for(tmp_path), "Vex", heard=["Veks", "it", "ab"])
    assert added == ["Veks"]                                         # an explicit short alias is kept; 'it'/'ab' not


def test_a_confirmed_split_alias_matches_in_any_case(tmp_path):
    p = spelling.path_for(tmp_path)
    e, added = spelling.save_entry(p, "ZorTek", heard=["zor tek", "zortek", "ZORTEK"])
    assert added == ["zor tek"]                                      # the term itself in another case is implied
    lex = spelling.Lexicon(p)
    assert lex.apply("use zor tek now") == "use ZorTek now"
    assert lex.apply("KWEL BRICKS") == "KWEL BRICKS"                 # (no such entry here)
    assert fix("use zor tek now") == "use zor tek now"               # unconfirmed: a lower-case split stays
    spelling.save_entry(spelling.path_for(tmp_path / "n"), "Notable", heard=["nota ble"])
    lex = spelling.Lexicon(spelling.path_for(tmp_path / "n"))
    assert lex.apply("so nota ble then") == "so Notable then"
    assert lex.apply("we are not able to go") == "we are not able to go"   # only the confirmed word sequence


def test_harvest_ignores_all_caps_words():
    assert spelling.harvest(["THE MARINES ARRIVED", "QUAL BRAX"], "Mariner") == []


def test_overlaps_take_the_closest_and_shortest_match():
    assert fix("Quel Brix B", ENTRIES) == "Quelbrix B"


# ---- harvest ----------------------------------------------------------------------------------------------------------
def test_harvest_collects_two_edit_variants_from_the_call_and_skips_known_ones():
    rows = ["we use Qual Brax for that", "Quel Brix", "Kwel Bricks", "what's up", "and Quell Brix today"]
    got = spelling.harvest(rows, "Quelbrix", known=["Kwel Bricks"])
    assert got == ["Qual Brax", "Quell Brix"]                         # split term itself is implied, not harvested


def test_harvest_never_takes_a_stopword_window_or_another_word():
    assert spelling.harvest(["the quality bricks", "Q U E L"], "Quelbrix") == []


# ---- the file ---------------------------------------------------------------------------------------------------------
def test_save_entry_merges_by_key_and_writes_atomically(tmp_path):
    p = spelling.path_for(tmp_path)
    e, added = spelling.save_entry(p, "Quelbrix", heard=["Kwel Bricks", "the", "Quelbrix"], note="one word")
    assert added == ["Kwel Bricks"]                                  # a stopword and the term itself are refused
    e, added = spelling.save_entry(p, "QuelBrix", heard=["Kwel Bricks", "Qual Brax"])
    assert added == ["Qual Brax"] and e["term"] == "QuelBrix"        # the newest written form wins
    e, added = spelling.save_entry(p, "Quelbrix", heard=["Kwel Brix"], keep_term=True)
    assert e["term"] == "QuelBrix" and added == ["Kwel Brix"]        # a harvest never re-cases a newer correction
    data = json.loads(p.read_text())
    assert [x["term"] for x in data["entries"]] == ["QuelBrix"]
    assert data["entries"][0]["heard"] == ["Kwel Bricks", "Qual Brax", "Kwel Brix"]
    assert data["entries"][0]["note"] == "one word"
    assert not [f for f in os.listdir(tmp_path) if f.endswith(".tmp")]


@pytest.mark.parametrize("term", ["", "  ", "1234", "x" * 41])
def test_an_unusable_term_is_refused(tmp_path, term):
    with pytest.raises(ValueError):
        spelling.save_entry(spelling.path_for(tmp_path), term)


@pytest.mark.parametrize("body", ["", "{not json", "[]", '{"entries": "x"}', '{"entries": [1, {"term": 5}]}'])
def test_a_bad_file_is_an_empty_lexicon(tmp_path, body):
    p = spelling.path_for(tmp_path)
    p.write_text(body)
    assert spelling.load(p) == [] and spelling.Lexicon(p).apply("Kwel Bricks") == "Kwel Bricks"


def test_the_lexicon_rereads_the_file_when_it_changes(tmp_path):
    p = spelling.path_for(tmp_path)
    lex = spelling.Lexicon(p)
    assert lex.apply("Qual Brax") == "Qual Brax"                     # no file yet
    spelling.save_entry(p, "Quelbrix", heard=["Qual Brax"])
    assert lex.apply("Qual Brax") == "Quelbrix"


def test_a_recheck_window_holds_the_old_matcher_until_forced(tmp_path):
    p = spelling.path_for(tmp_path)
    lex = spelling.Lexicon(p, recheck_s=3600)
    lex.current()
    spelling.save_entry(p, "Quelbrix", heard=["Qual Brax"])
    assert lex.apply("Qual Brax") == "Qual Brax"
    lex.current(force=True)
    assert lex.apply("Qual Brax") == "Quelbrix"


def test_instruction_line_names_each_term_and_its_note():
    line = spelling.instruction_line([{"term": "Quelbrix", "heard": [], "note": "one word"}])
    assert "Quelbrix (one word)" in line
    assert spelling.instruction_line([]) == ""


def test_apply_is_fast_enough_for_every_frame():
    import time
    entries = [{"term": f"Term{chr(97 + i % 26)}{i:03d}x", "heard": [f"Tem {i}"]} for i in range(50)]
    m = spelling.Matcher(entries)
    line = "and then we talked about the plan for the quarter and what the team should do next " * 3
    best = float("inf")
    for _ in range(5):                                               # best of 5: the box is shared and throttled
        t0 = time.perf_counter()
        for _ in range(20):
            m.apply(line)
        best = min(best, (time.perf_counter() - t0) / 20)
    assert best < 0.01
