"""A voice turn's prompt lists at most ARTURO_VOICE_DECISIONS_MAX pending decisions (default 10); text turns list all."""
import importlib.util
import pathlib

SRC = pathlib.Path("services/arturo/arturo-proxy.py")


def _proxy():
    spec = importlib.util.spec_from_file_location("arturo_proxy_decisions_cap", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_default_is_ten_and_zero_means_all(monkeypatch):
    mod = _proxy()
    monkeypatch.delenv("ARTURO_VOICE_DECISIONS_MAX", raising=False)
    assert mod._voice_decisions_max() == 10
    monkeypatch.setenv("ARTURO_VOICE_DECISIONS_MAX", "0")
    assert mod._voice_decisions_max() is None
    monkeypatch.setenv("ARTURO_VOICE_DECISIONS_MAX", "junk")
    assert mod._voice_decisions_max() == 10


def test_only_the_voice_channel_passes_the_cap():
    src = SRC.read_text()
    assert ('max_lines=_voice_decisions_max() if calling_channel == "voice"' in src.replace("\n", " ")
            or "max_lines=_voice_decisions_max() if calling_channel == \"voice\"" in src)


# ---- voice memory cap: 57 saved notes were 12.8K chars of every voice prompt -------------------------------------
def _notes():
    notes = [{"category": "behavior", "note": f"Behavior rule {i}: keep it short." * 3} for i in range(5)]
    notes += [{"category": "preference", "note": "Prefers ET times."}]
    notes += [{"category": "project" if i % 2 else "fact", "note": f"Synthetic fact {i}. " + "x" * 180} for i in range(40)]
    return notes


def test_voice_notes_keep_every_rule_and_the_newest_facts_within_the_cap():
    mod = _proxy()
    lines, more = mod._voice_note_lines(_notes(), cap=4000)
    text = "\n".join(lines)
    assert all(f"Behavior rule {i}" in text for i in range(5)) and "Prefers ET times." in text
    assert "Synthetic fact 39." in text and "Synthetic fact 0." not in text      # newest kept, oldest left out
    assert len(text) <= 4000 and more > 0


def test_text_turns_keep_every_note():
    mod = _proxy()
    lines, more = mod._voice_note_lines(_notes(), cap=None)
    assert more == 0 and len(lines) == len(_notes())


def test_knowledge_notes_returns_every_saved_note_filtered(monkeypatch):
    mod = _proxy()
    monkeypatch.setattr(mod, "load_voice_memory", lambda: {"notes": _notes()})
    out = mod.execute_tool("knowledge", {"query": "fact 0.", "category": "notes"})
    assert "Synthetic fact 0." in out and "Behavior rule" not in out
    everything = mod.execute_tool("knowledge", {"query": "", "category": "notes"})
    assert everything.count("\n") >= len(_notes()) - 1


def test_knowledge_decisions_returns_the_full_uncapped_list(monkeypatch):
    mod = _proxy()
    seen = {}

    def fake(gw_get, focused_session=None, max_detail=1, include_approvals=True, max_lines=None):
        seen["max_lines"] = max_lines
        return "DECISIONS AWAITING THE OPERATOR:\nall of them"
    monkeypatch.setattr(mod._delib_mod(), "deliberation_context", fake)
    assert "all of them" in mod.execute_tool("knowledge", {"query": "", "category": "decisions"})
    assert seen["max_lines"] is None
