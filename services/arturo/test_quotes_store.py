"""Plan step 2: the quotes store (C1 stable keys, C2 immutability and speaker rules). Synthetic data only."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from services.arturo import quotes_store as qs

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# --- C1: text_norm and the key formula ---------------------------------------------------------------------

def test_text_norm_collapses_whitespace_folds_quotes_and_dashes_keeps_case():
    assert qs.text_norm("  Ship\tthe   “New”\n build — it’s ready ") == \
        'Ship the "New" build - it\'s ready'
    assert qs.text_norm("A") != qs.text_norm("a")


def test_quote_id_is_sha256_of_unit_separated_parts():
    want = hashlib.sha256(b"cli\x1fsess\x1fturn").hexdigest()
    assert qs.quote_id("cli", "sess", "turn") == want


def test_iso_utc_canonical_forms():
    assert qs.iso_utc(0) == "1970-01-01T00:00:00.000Z"
    assert qs.iso_utc("2026-10-01T10:00:00Z") == "2026-10-01T10:00:00.000Z"
    ms = qs.iso_utc("2026-10-01T10:00:00.123456+00:00")          # milliseconds kept, the rest truncated
    assert ms[:19] == "2026-10-01T10:00:00" and ms[19:] == ".123Z"
    shifted = qs.iso_utc("2026-10-01T12:00:00.5+02:00")           # an offset is moved to UTC
    assert shifted[:19] == "2026-10-01T10:00:00" and shifted[19:] == ".500Z"


KEY_CASES = {
    "cli": (qs.key_cli, ("sess-1", "u-1"), None),
    "cli-day": (qs.key_cli_day, ("seat-a", "2026-08-01", "2026-08-01T10:00:00Z", "fix the build"), 3),
    "voice-thread": (qs.key_voice_thread, ("thread-1", 4), None),
    "voice-log-msgid": (qs.key_voice_log, (None, "voice", "2026-10-01T10:00:00Z", "m-1", "user", "hello there"), 5),
    "voice-log-nomsgid": (qs.key_voice_log, ("conv-1", "voice", "2026-10-01T10:00:00Z", None, "user", "hello"), 5),
    "recording": (qs.key_recording, ("rec-1", 3, 12.3456), None),
}


@pytest.mark.parametrize("name", sorted(KEY_CASES))
def test_each_key_same_input_same_id(name):
    fn, args, _ = KEY_CASES[name]
    a, b = fn(*args), fn(*args)
    assert a == b and len(a) == 3 and qs.quote_id(*a) == qs.quote_id(*b)


@pytest.mark.parametrize("name", sorted(KEY_CASES))
def test_each_key_text_changes_id_only_where_text_is_in_the_key(name):
    fn, args, text_at = KEY_CASES[name]
    if text_at is None:
        return                                   # no text argument at all: text cannot move these ids
    changed = list(args)
    changed[text_at] = changed[text_at] + "!"
    moved = qs.quote_id(*fn(*args)) != qs.quote_id(*fn(*changed))
    assert moved == (name != "voice-log-msgid"), name


def test_key_shapes_follow_the_c1_table():
    assert qs.key_cli("S", "U") == ("cli", "S", "U")
    src, ref, key = qs.key_cli_day("seat-a", "2026-08-01", "2026-08-01T10:00:00Z", "fix  the build")
    assert (src, ref) == ("cli-day", "seat-a:2026-08-01")
    assert key == "2026-08-01T10:00:00.000Z:" + hashlib.sha256(b"fix the build").hexdigest()[:16]
    assert qs.key_voice_thread("T", 7) == ("voice", "T", "7")
    assert qs.key_voice_log(None, "voice", "2026-10-01T23:59:59+00:00", "M", "user", "x") == \
        ("voice", "voice:2026-10-01", "M")
    assert qs.key_voice_log("C", "voice", "2026-10-01T10:00:00Z", None, "user", "x") == \
        ("voice", "C", "2026-10-01T10:00:00.000Z:user:" + hashlib.sha256(b"x").hexdigest()[:16])
    assert qs.key_recording("R", 3, 12.3456) == ("recording", "R", "3:12346")


def test_keys_are_stable_across_processes():
    """No per-process salt (e.g. hash()) anywhere: a fresh interpreter with another hash seed agrees."""
    code = ("import json; from services.arturo import quotes_store as qs; from services.arturo.test_quotes_store "
            "import KEY_CASES as K; print(json.dumps({n: qs.quote_id(*f(*a)) for n, (f, a, _) in K.items()}))")
    out = subprocess.run([sys.executable, "-c", code], cwd=_ROOT, capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONHASHSEED": "12345"}).stdout
    assert json.loads(out) == {n: qs.quote_id(*f(*a)) for n, (f, a, _) in KEY_CASES.items()}


# --- C2: immutability and the speaker rules -----------------------------------------------------------------

@pytest.fixture()
def con(tmp_path):
    c = qs.open_db(str(tmp_path / "quotes.db"))
    qs.add_conversation(c, {"conv_id": "recording:rec-1", "source": "recording", "source_ref": "rec-1",
                            "title": "t", "started_at": None, "ended_at": None, "meta": {}})
    for i, (label, text) in enumerate([("Pat Example", "hello"), ("SPEAKER_1", "hi"), ("Pat Example", "bye")]):
        src, ref, key = qs.key_recording("rec-1", i, float(i))
        qs.add_quote(c, {"quote_id": qs.quote_id(src, ref, key), "source": src, "turn_key": key,
                         "conv_id": "recording:rec-1", "seq": i, "ts": qs.iso_utc(i), "speaker": None,
                         "speaker_raw": label, "speaker_how": "unattributed", "text": text,
                         "locator": f"recording:rec-1:{i}", "pasted": 0, "meta": {}})
    c.commit()
    yield c
    c.close()


IMMUTABLE = ("quote_id", "conv_id", "seq", "ts", "text", "text_norm_hash", "locator", "speaker_raw")


@pytest.mark.parametrize("col", IMMUTABLE)
def test_update_of_an_immutable_column_raises(con, col):
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        con.execute(f"UPDATE quotes SET {col} = {col} WHERE seq = 0")


def test_delete_raises(con):
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        con.execute("DELETE FROM quotes WHERE seq = 0")
    assert con.execute("SELECT COUNT(*) FROM quotes").fetchone()[0] == 3


def test_speaker_cannot_be_set_directly(con):
    with pytest.raises(sqlite3.DatabaseError, match="speaker_map"):
        con.execute("UPDATE quotes SET speaker = 'pat', speaker_how = 'alias' WHERE seq = 0")


def test_generic_label_inference_raises_in_python_and_in_sql(con):
    with pytest.raises(ValueError, match="generic"):
        qs.map_speaker(con, "rec-1", "SPEAKER_1", "pat", "alias")
    with pytest.raises(sqlite3.DatabaseError, match="generic"):
        con.execute("INSERT INTO speaker_map(recording_id, label, speaker, how, mapped_at) "
                    "VALUES ('rec-1', 'SPEAKER_1', 'pat', 'by-elimination', 'now')")
    with pytest.raises(sqlite3.DatabaseError, match="generic"):
        con.execute("INSERT INTO quotes(quote_id, source, turn_key, conv_id, seq, ts, speaker, speaker_raw, "
                    "speaker_how, text, text_norm_hash, locator) VALUES ('q', 'recording', 'k', 'recording:rec-1', "
                    "9, 't', 'pat', 'Unknown Speaker 2', 'alias', 'x', 'h', 'l')")
    assert con.execute("SELECT speaker FROM quotes WHERE seq = 1").fetchone()[0] is None


def test_mapping_a_named_label_sets_speaker_and_writes_history(con):
    qs.map_speaker(con, "rec-1", "Pat Example", "pat", "alias")
    con.commit()
    rows = con.execute("SELECT seq, speaker, speaker_how FROM quotes ORDER BY seq").fetchall()
    assert rows == [(0, "pat", "alias"), (1, None, "unattributed"), (2, "pat", "alias")]
    hist = con.execute("SELECT old_speaker, new_speaker, old_how, new_how FROM speaker_history").fetchall()
    assert hist == [(None, "pat", "unattributed", "alias")] * 2
    qs.map_speaker(con, "rec-1", "Pat Example", "pat-2", "manual")      # a person corrects it later
    assert con.execute("SELECT COUNT(*) FROM speaker_history").fetchone()[0] == 4
    qs.map_speaker(con, "rec-1", "Pat Example", "pat-2", "manual")      # same again: no change, no history
    assert con.execute("SELECT COUNT(*) FROM speaker_history").fetchone()[0] == 4


def test_speaker_history_and_map_are_append_only(con):
    qs.map_speaker(con, "rec-1", "Pat Example", "pat", "alias")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        con.execute("UPDATE speaker_history SET new_speaker = 'x'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        con.execute("DELETE FROM speaker_history")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        con.execute("DELETE FROM speaker_map")


def test_a_manual_mapping_may_name_a_generic_label(con):
    qs.map_speaker(con, "rec-1", "SPEAKER_1", "pat", "manual")
    assert con.execute("SELECT speaker, speaker_how FROM quotes WHERE seq = 1").fetchone() == ("pat", "manual")


def test_sync_never_overrides_a_manual_mapping(con):
    qs.map_speaker(con, "rec-1", "Pat Example", "pat-2", "manual")
    assert qs.map_speaker(con, "rec-1", "Pat Example", "pat", "alias") is False
    assert con.execute("SELECT speaker FROM quotes WHERE seq = 0").fetchone()[0] == "pat-2"


def test_a_quote_added_after_its_label_was_mapped_gets_the_mapping(con):
    qs.map_speaker(con, "rec-1", "Pat Example", "pat", "alias")
    src, ref, key = qs.key_recording("rec-1", 9, 9.0)
    qs.add_quote(con, {"quote_id": qs.quote_id(src, ref, key), "source": src, "turn_key": key,
                       "conv_id": "recording:rec-1", "seq": 9, "ts": qs.iso_utc(9), "speaker": None,
                       "speaker_raw": "Pat Example", "speaker_how": "unattributed", "text": "later",
                       "locator": "recording:rec-1:9", "pasted": 0, "meta": {}})
    assert con.execute("SELECT speaker FROM quotes WHERE seq = 9").fetchone()[0] == "pat"


@pytest.mark.parametrize("label,generic", [
    ("SPEAKER_0", True), ("SPEAKER_ 12", True), ("Unknown Speaker 3", True), ("Unknown Speaker3", True),
    ("Unknown Speaker", False), ("SPEAKER_A", False), ("speaker_1", False), ("Pat Example", False),
    ("SPEAKER_1 x", False), ("Unknown Speaker 2 (guest)", False), ("", False)])
def test_generic_rule_agrees_in_python_and_sql(con, label, generic):
    assert qs.is_generic(label) is generic
    assert bool(con.execute(f"SELECT {qs.SQL_IS_GENERIC.format(col=':label')}", {"label": label}).fetchone()[0]) \
        is generic


def test_add_quote_is_idempotent(con):
    row = con.execute("SELECT quote_id FROM quotes WHERE seq = 0").fetchone()[0]
    src, ref, key = qs.key_recording("rec-1", 0, 0.0)
    assert qs.quote_id(src, ref, key) == row
    before = con.total_changes
    assert qs.add_quote(con, {"quote_id": row, "source": src, "turn_key": key, "conv_id": "recording:rec-1",
                              "seq": 0, "ts": qs.iso_utc(0), "speaker": None, "speaker_raw": "Pat Example",
                              "speaker_how": "unattributed", "text": "hello", "locator": "recording:rec-1:0",
                              "pasted": 0, "meta": {}}) is False
    assert con.total_changes == before


def test_for_conversation_returns_turns_in_order(con, tmp_path):
    con.commit()
    got = qs.for_conversation("recording:rec-1", db_path=str(tmp_path / "quotes.db"))
    assert [q["text"] for q in got] == ["hello", "hi", "bye"]
    assert got[0]["speaker_raw"] == "Pat Example" and got[0]["text_norm_hash"] == qs.norm_hash("hello")
    assert qs.for_conversation("nope", db_path=str(tmp_path / "quotes.db")) == []


# --- round 3: a source scrubbed after the fact keeps its ids ------------------------------------------------

def test_redaction_placeholders_fold_to_one_key():
    ours = "deploy with [REDACTED:stripe-like] and Bearer [REDACTED:auth-header] now"
    fleet = "deploy with <REDACTED> and Bearer <REDACTED> now"
    assert qs.key_hash(ours) == qs.key_hash(fleet) == qs.key_hash("deploy  with [redacted: key] and Bearer <REDACTED> now")
    assert qs.key_hash(ours) != qs.key_hash("deploy with <REDACTED> now")
    assert qs.key_cli_day("a", "2026-08-01", 0, ours) == qs.key_cli_day("a", "2026-08-01", 0, fleet)
    assert qs.key_voice_log(None, "voice", 0, None, "user", ours) == qs.key_voice_log(None, "voice", 0, None, "user", fleet)
    assert qs.key_hash("plain words") == qs.norm_hash("plain words")      # no placeholder: the C1 hash as before
