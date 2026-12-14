# test_spelling_finalize.py — finalize_from_client runs the spelling lexicon over the WHOLE call: the lines from before
# a mid-call correction (which went out uncorrected) are fixed in the saved journal and in the caller's own lines that
# go to the thread; tool turns stay as they were. The proxy's set_spelling tool writes the same file. Synthetic names.
import importlib.util
import json
import os
from pathlib import Path

from services.arturo import spelling
from services.arturo.conftest import as_fleet

REPO = Path(__file__).resolve().parents[2]


def _load_proxy(scratch, lex_path):
    os.environ["ARTURO_VOICE_CALLS_DIR"] = str(scratch)
    spec = importlib.util.spec_from_file_location("arturo_proxy_spelling",
                                                  str(REPO / "services" / "arturo" / "arturo-proxy.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.SPELLING_FILE = lex_path
    m._GM_INJECT_ENABLED = False
    m.NATIVE_TOOL_LEDGER = scratch / "no-ledger.sqlite3"
    return as_fleet(m)


def _journal(scratch, turns):
    d = {"call_id": "vc_client_spell01", "started_at": 1000.0, "ended_at": 1100.0, "page": "client",
         "status": "ended", "source": "client", "conv_id": "native-spell01", "turns": turns}
    (scratch / "vc_client_spell01.json").write_text(json.dumps(d))


def test_finalize_fixes_every_line_of_the_call_including_those_before_the_correction(tmp_path):
    scratch = tmp_path / "voice-calls"
    scratch.mkdir()
    lex_path = spelling.path_for(tmp_path / "arturo")
    m = _load_proxy(scratch, lex_path)
    _journal(scratch, [
        {"role": "user", "text": "we use Qual Brax for that", "ts": 1001.0},
        {"role": "arturo", "text": "Got it, Quel Brix.", "ts": 1002.0},
        {"role": "user", "text": "it's one word", "ts": 1003.0},
        {"role": "tool", "tool": "set_spelling", "text": "Qual Brax", "ts": 1004.0},
        {"role": "arturo", "text": "Saved: Quelbrix.", "ts": 1005.0},
        {"role": "user", "text": "and Quell Brix's plan, what's up", "ts": 1006.0},
    ])
    # the proxy's own tool writes the entry (heard forms as the backend passed them)
    out = m.execute_tool("set_spelling", {"term": "Quelbrix", "heard": ["Qual Brax"], "note": "one word"})
    assert out == "Spelling saved: Quelbrix (fixing: Qual Brax)"
    assert m.finalize_from_client(client_call_id="vc_client_spell01") is True
    j = json.loads((scratch / "vc_client_spell01.json").read_text())
    said = [t["text"] for t in j["turns"] if t.get("role") in ("user", "arturo")]
    assert said == ["we use Quelbrix for that", "Got it, Quelbrix.", "it's one word", "Saved: Quelbrix.",
                    "and Quelbrix's plan, what's up"]
    assert [t["text"] for t in j["turns"] if t.get("role") == "tool"] == ["Qual Brax"]   # tool turns untouched


def test_set_spelling_refuses_an_unusable_term_and_finalize_without_a_lexicon_changes_nothing(tmp_path):
    scratch = tmp_path / "voice-calls"
    scratch.mkdir()
    lex_path = spelling.path_for(tmp_path / "arturo")
    m = _load_proxy(scratch, lex_path)
    assert m.execute_tool("set_spelling", {"term": "  "}).startswith("Not saved: ")
    assert not lex_path.exists()
    assert m.execute_tool("set_spelling", {"term": "Vex", "heard": ["Veks", "the"]}) == \
        "Spelling saved: Vex (fixing: Veks); not used, too short or too common: the"
    lex_path.unlink()                                                # finalize below runs with no lexicon at all
    _journal(scratch, [{"role": "user", "text": "we use Qual Brax", "ts": 1001.0}])
    assert m.finalize_from_client(client_call_id="vc_client_spell01") is True
    j = json.loads((scratch / "vc_client_spell01.json").read_text())
    assert [t["text"] for t in j["turns"] if t.get("role") == "user"] == ["we use Qual Brax"]


def test_set_spelling_is_a_listed_tool_with_a_step_label_and_a_save_receipt():
    from services.arturo import live_steps, voice_guards
    from services.arturo.native import tools as ntools
    assert voice_guards.is_side_effecting("set_spelling")
    assert "set_spelling" in ntools.CLAIM_BACKERS["save"]
    assert ntools.action_ok("set_spelling", "Spelling saved: Quelbrix")
    assert not ntools.action_ok("set_spelling", "Not saved: the spelling list is full (200)")
    assert live_steps._PHRASES["set_spelling"] == "Saving a spelling"
