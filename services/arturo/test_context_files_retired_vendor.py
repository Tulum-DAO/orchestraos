"""A context view line that names a retired voice vendor (voice_vendor.RETIRED) never reaches Arturo's turn context.

2027-01-01: a decisions.md line from an old card offered "a top-up or a move to Hume" after Hume had retired its voice
API, and Arturo repeated it on a call. The reader drops such lines and says so in the view's detail (doctor prints it)."""
from datetime import datetime, timedelta, timezone

from services.arturo import context_files as C
from services.arturo import voice_vendor

NOW = datetime(2027, 1, 1, 21, 0, tzinfo=timezone.utc)


def _write(tmp_path, body):
    p = tmp_path / "decisions.md"
    as_of = NOW - timedelta(minutes=5)
    p.write_text(f"as_of: {as_of:%Y-%m-%dT%H:%M:%SZ}\nstale_after: {as_of + timedelta(days=1):%Y-%m-%dT%H:%M:%SZ}\n"
                 f"sources: c0110ed411d9b\n---\n{body}")
    return p


def test_hume_is_retired_in_the_vendor_table():
    assert "hume" in voice_vendor.RETIRED


def test_a_line_naming_a_retired_vendor_is_dropped_and_flagged(tmp_path):
    p = _write(tmp_path, "Card apr_x (gm): top up OpenAI, or move phone calls to Hume. [c:c0110ed411d9b]\n"
                         "Phone calls keep using ElevenLabs if no answer. [c:c0110ed411d9b]\n")
    v = C.read_view(p, "decisions", now=NOW)
    assert v.status == C.FRESH
    assert v.lines == ["Phone calls keep using ElevenLabs if no answer."]
    assert "retired" in v.detail and "1" in v.detail


def test_case_and_possessive_forms_are_caught(tmp_path):
    p = _write(tmp_path, "HUME's voice could take over. [c:c0110ed411d9b]\nA plain line. [c:c0110ed411d9b]\n")
    assert C.read_view(p, "decisions", now=NOW).lines == ["A plain line."]


def test_a_word_that_merely_contains_the_name_is_kept(tmp_path):
    p = _write(tmp_path, "Resume the exhumed plan. [c:c0110ed411d9b]\n")
    assert C.read_view(p, "decisions", now=NOW).lines == ["Resume the exhumed plan."]


def test_a_view_of_only_retired_vendor_lines_is_empty_not_fresh(tmp_path):
    p = _write(tmp_path, "Move calls to Hume. [c:c0110ed411d9b]\n")
    v = C.read_view(p, "decisions", now=NOW)
    assert v.status == C.EMPTY and v.lines == []


def test_the_rendered_block_never_carries_the_retired_name(tmp_path):
    d = C.context_dir(tmp_path)
    d.mkdir(parents=True)
    as_of = NOW - timedelta(minutes=5)
    hdr = f"as_of: {as_of:%Y-%m-%dT%H:%M:%SZ}\nstale_after: {as_of + timedelta(days=1):%Y-%m-%dT%H:%M:%SZ}\nsources: c1\n---\n"
    (d / "decisions.md").write_text(hdr + "Top up or a move to Hume. [c:c1]\nKeep ElevenLabs. [c:c1]\n")
    (d / "now.md").write_text(hdr + "The operator is in a meeting. [c:c1]\n")
    for voice in (True, False):
        text = C.block(tmp_path, voice=voice, now=NOW, zone=timezone.utc) or ""
        assert "Keep ElevenLabs." in text
        assert "hume" not in text.lower()


def test_a_bad_retired_table_drops_nothing_and_never_raises(tmp_path, monkeypatch):
    p = _write(tmp_path, "A plain line. [c:c0110ed411d9b]\n")
    for table in ({1: "retired"}, {b"hume": "retired"}, {"": "retired"}):
        monkeypatch.setattr(voice_vendor, "RETIRED", table)
        assert C.read_view(p, "decisions", now=NOW).lines == ["A plain line."]
