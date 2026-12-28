"""Voice-ID shadow: which voice in a recording is the owner's, scored against a voice profile.

The profile is built only from recordings the owner confirmed (edited in Pocket, or a which-voice answer).
Each recording's speakers are scored by cosine against it; the decision assigns the top voice only when it
clears a threshold AND beats the runner-up by a margin, otherwise abstains. In shadow nothing changes but a
log line per (call, content hash). The embedder is injected: no model, no audio, all data synthetic."""
import json
import os
import sqlite3

import pytest

from postcall import voiceprint

OWNER = "Sam Rivera"


@pytest.fixture(autouse=True)
def owner_name(monkeypatch):
    monkeypatch.setenv("POSTCALL_SHAW_NAMES", OWNER)


# --------------------------------------------------------------------------- decision

def test_assigns_the_top_voice_above_the_threshold_and_margin():
    d = voiceprint.decide({"SPEAKER_00": 0.86, "SPEAKER_01": 0.41}, threshold=0.70, margin=0.15)
    assert d["decision"] == "assign" and d["label"] == "SPEAKER_00"
    assert d["top"] == 0.86 and d["runner_up_label"] == "SPEAKER_01" and d["runner_up"] == 0.41
    assert d["margin"] == pytest.approx(0.45)


def test_abstains_below_the_threshold():
    d = voiceprint.decide({"SPEAKER_00": 0.66, "SPEAKER_01": 0.20}, threshold=0.70, margin=0.15)
    assert d["decision"] == "abstain" and d["reason"] == "below_threshold"


def test_abstains_when_the_runner_up_is_too_close():
    d = voiceprint.decide({"SPEAKER_00": 0.86, "SPEAKER_01": 0.80}, threshold=0.70, margin=0.15)
    assert d["decision"] == "abstain" and d["reason"] == "close_runner_up"
    assert d["label"] == "SPEAKER_00"                 # the likely voice is still named


def test_one_scorable_voice_counts_its_whole_score_as_margin():
    d = voiceprint.decide({"SPEAKER_00": 0.81}, threshold=0.70, margin=0.15)
    assert d["decision"] == "assign" and d["runner_up_label"] is None and d["margin"] == pytest.approx(0.81)


def test_no_scorable_voice_abstains():
    d = voiceprint.decide({}, threshold=0.70, margin=0.15)
    assert d["decision"] == "abstain" and d["reason"] == "no_voice" and d["label"] is None


# --------------------------------------------------------------------------- clips

def test_clips_take_the_longest_turns_up_to_the_cap_and_cut_one_long_segment():
    spans = [(0.0, 3.0), (10.0, 4000.0), (5000.0, 5004.0)]          # a 66-minute "turn" Pocket wrote
    clips = voiceprint.plan_clips(spans, cap=60.0, floor=8.0)
    assert clips == [(10.0, 70.0)]


def test_clips_add_turns_longest_first_until_the_cap():
    clips = voiceprint.plan_clips([(0.0, 5.0), (20.0, 50.0), (60.0, 100.0)], cap=60.0, floor=8.0)
    assert clips == [(60.0, 100.0), (20.0, 40.0)]


def test_a_speaker_with_too_little_speech_has_no_clips():
    assert voiceprint.plan_clips([(0.0, 3.0), (5.0, 9.0)], cap=60.0, floor=8.0) == []


def test_speaker_spans_skip_turns_under_a_second_and_a_half():
    t = {"transcriptSegments": [{"speaker": "A", "start": 0.0, "end": 1.0},
                                {"speaker": "A", "start": 2.0, "end": 9.0},
                                {"speaker": "B", "start": 9.0, "end": 12.0}]}
    assert voiceprint.speaker_spans(t) == {"A": [(2.0, 9.0)], "B": [(9.0, 12.0)]}


def test_speaker_spans_read_the_timestamped_text_transcript_when_there_are_no_segments():
    # Pocket's newer transcript.json: one "[MM:SS] LABEL: text" string (hours as [H:MM:SS]), no segment
    # list. A turn runs to the next line's stamp; the last line has no end and is left out.
    t = {"transcript": "[00:03] SPEAKER_00: hello there\n[00:11] SPEAKER_01: one second\n"
                       "[00:12] SPEAKER_00: ok\n[00:20] Sam Rivera: a name with a space\n"
                       "[59:58] SPEAKER_01: late\n[1:00:10] SPEAKER_00: past the hour\n"
                       "[1:00:30] SPEAKER_01: last line"}
    assert voiceprint.speaker_spans(t) == {"SPEAKER_00": [(3.0, 11.0), (12.0, 20.0), (3610.0, 3630.0)],
                                           "Sam Rivera": [(20.0, 3598.0)], "SPEAKER_01": [(3598.0, 3610.0)]}


def test_segments_win_over_the_text_transcript_and_junk_lines_are_ignored():
    t = {"transcriptSegments": [{"speaker": "A", "start": 0.0, "end": 9.0}],
         "transcript": "[00:00] B: other\n[00:30] B: more"}
    assert voiceprint.speaker_spans(t) == {"A": [(0.0, 9.0)]}
    t = {"transcript": "no stamp here\n[00:00] A: one\n[xx:10] A: bad\n[00:20] B: two\n[00:40] A: end"}
    assert voiceprint.speaker_spans(t) == {"A": [(0.0, 20.0)], "B": [(20.0, 40.0)]}
    assert voiceprint.speaker_spans({"transcript": 7}) == {}


# --------------------------------------------------------------------------- profile

def _vec(*xs):
    return list(xs)


def test_the_profile_keeps_the_latest_fifty_and_its_centroid_is_unit_length(tmp_path):
    p = voiceprint.Profile(str(tmp_path / "profile.json"))
    for i in [7, 3, 54, 0, 22] + [i for i in range(55) if i not in (7, 3, 54, 0, 22)]:   # out of order
        p.add(f"rec{i:02d}", f"2026-10-01T00:00:{i:02d}Z", _vec(1.0, 0.0))
    p.save()
    again = voiceprint.Profile(str(tmp_path / "profile.json"))
    assert sorted(again.refs()) == [f"rec{i:02d}" for i in range(5, 55)]      # the newest fifty
    assert again.centroid() == pytest.approx([1.0, 0.0])


def test_adding_a_known_recording_again_does_not_duplicate_it(tmp_path):
    p = voiceprint.Profile(str(tmp_path / "profile.json"))
    p.add("rec1", "2026-10-01T00:00:00Z", _vec(1.0, 0.0))
    p.add("rec1", "2026-10-01T00:00:00Z", _vec(0.0, 1.0))
    assert [e["ref"] for e in p.entries] == ["rec1"]


# --------------------------------------------------------------------------- confirmed set + shadow

def _recording(root, name, rid, speakers, *, owner_edited=False, date="2026-12-01T15:00:00Z", text=False):
    d = os.path.join(root, name)
    os.makedirs(d)
    meta = {"recording_id": rid, "title": name, "created_at": date}
    if owner_edited:
        meta["owner_edited_at"] = "2026-12-02T10:00:00Z"
    json.dump(meta, open(os.path.join(d, "meta.json"), "w"))
    segs, t = [], 0.0
    for label in speakers:
        segs.append({"speaker": label, "start": t, "end": t + 30.0, "text": "synthetic"}); t += 30.0
    if text:      # Pocket's newer shape: one timestamped string, no segment list
        lines = [f"[{int(g['start']) // 60:02d}:{int(g['start']) % 60:02d}] {g['speaker']}: synthetic" for g in segs]
        body = {"recordingId": rid, "transcript": "\n".join(lines + [f"[{int(t) // 60:02d}:{int(t) % 60:02d}] X: bye"])}
    else:
        body = {"recordingId": rid, "transcriptSegments": segs}
    json.dump(body, open(os.path.join(d, "transcript.json"), "w"))
    open(os.path.join(d, "audio.m4a"), "wb").close()
    return d


def _ledger(path, calls=(), answers=()):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE calls (call_id TEXT, content_hash TEXT, status TEXT, created_at TEXT)")
    c.execute("CREATE TABLE voice_requests (call_id TEXT, state TEXT, labels_json TEXT)")
    c.executemany("INSERT INTO calls VALUES (?,?,?,?)", calls)
    c.executemany("INSERT INTO voice_requests VALUES (?,?,?)", answers)
    c.commit()
    c.close()


OWNER_VEC, OTHER_VEC = [1.0, 0.0], [0.0, 1.0]


def _embedder(voices):
    """Fake embedder: {rec dir name: {label: vector}}; records what it was asked."""
    asked = []

    def embed(rec_dir, clips):
        name = os.path.basename(rec_dir)
        asked.append((name, sorted(clips)))
        return {label: voices[name].get(label) for label in clips}
    embed.asked = asked
    return embed


def test_only_owner_confirmed_recordings_build_the_profile(tmp_path):
    root = str(tmp_path / "rec")
    _recording(root, "edited", "r-edited", [OWNER, "Dana Reyes"], owner_edited=True)
    _recording(root, "guessed", "r-guessed", [OWNER, "Dana Reyes"])                 # Pocket's guess only
    _recording(root, "answered", "r-answered", ["SPEAKER_00", "SPEAKER_01"])
    led = str(tmp_path / "ledger.db")
    _ledger(led, answers=[("pocket:r-answered", "applied", json.dumps(["SPEAKER_01"])),
                          ("pocket:r-guessed", "dismissed", None)])
    got = {(c["ref"], c["label"]) for c in voiceprint.confirmed(root, led)}
    assert got == {("edited", OWNER), ("answered", "SPEAKER_01")}


def test_enroll_adds_each_confirmed_voice_once(tmp_path):
    root = str(tmp_path / "rec")
    _recording(root, "edited", "r-edited", [OWNER, "Dana Reyes"], owner_edited=True)
    led = str(tmp_path / "ledger.db")
    _ledger(led)
    emb = _embedder({"edited": {OWNER: OWNER_VEC}})
    prof = str(tmp_path / "profile.json")
    assert voiceprint.enroll(root, led, embed=emb, profile_path=prof) == 1
    assert voiceprint.enroll(root, led, embed=emb, profile_path=prof) == 0
    assert emb.asked == [("edited", [OWNER])]                # only the owner's voice, only once
    assert voiceprint.Profile(prof).centroid() == pytest.approx(OWNER_VEC)


def _shadow_world(tmp_path):
    root = str(tmp_path / "rec")
    _recording(root, "call-a", "r-a", ["SPEAKER_00", "SPEAKER_01"])
    _recording(root, "call-b", "r-b", ["SPEAKER_00", "SPEAKER_01"])
    led = str(tmp_path / "ledger.db")
    _ledger(led, calls=[("pocket:r-a", "h1", "recorded", "2026-12-20T00:00:00Z"),
                        ("pocket:r-b", "h2", "failed_final", "2026-12-21T00:00:00Z"),
                        ("pocket:r-gone", "h3", "recorded", "2026-12-21T00:00:00Z")])
    prof = voiceprint.Profile(str(tmp_path / "profile.json"))
    prof.add("enrolled", "2026-11-01T00:00:00Z", OWNER_VEC)
    prof.save()
    emb = _embedder({"call-a": {"SPEAKER_00": [0.95, 0.31], "SPEAKER_01": OTHER_VEC},
                     "call-b": {"SPEAKER_00": [0.7, 0.7], "SPEAKER_01": [0.72, 0.69]}})
    return root, led, str(tmp_path / "profile.json"), str(tmp_path / "shadow.jsonl"), emb


def test_shadow_logs_one_decision_per_call_and_content_hash(tmp_path):
    root, led, prof, log, emb = _shadow_world(tmp_path)
    assert voiceprint.shadow(root, led, embed=emb, profile_path=prof, log_path=log) == 2
    assert voiceprint.shadow(root, led, embed=emb, profile_path=prof, log_path=log) == 0   # never re-scored
    rows = {r["call_id"]: r for r in map(json.loads, open(log))}
    assert set(rows) == {"pocket:r-a", "pocket:r-b"}          # a call with no recording folder is skipped
    a, b = rows["pocket:r-a"], rows["pocket:r-b"]
    assert a["content_hash"] == "h1" and a["decision"] == "assign" and a["label"] == "SPEAKER_00"
    assert a["runner_up_label"] == "SPEAKER_01" and a["margin"] > 0.15
    assert b["decision"] == "abstain" and b["reason"] == "close_runner_up"
    assert a["threshold"] == voiceprint.THRESHOLD and a["margin_min"] == voiceprint.MARGIN


def test_shadow_changes_nothing_but_its_own_log(tmp_path):
    root, led, prof, log, emb = _shadow_world(tmp_path)
    before = {p: open(p, "rb").read() for p in (led, prof)}
    voiceprint.shadow(root, led, embed=emb, profile_path=prof, log_path=log)
    assert {p: open(p, "rb").read() for p in (led, prof)} == before
    assert not os.path.exists(os.environ["APPROVAL_DB_PATH"])
    assert not os.path.exists(os.environ["ACCOUNTABILITY_DB"])


def test_shadow_without_a_profile_scores_nothing(tmp_path):
    root, led, _, log, emb = _shadow_world(tmp_path)
    assert voiceprint.shadow(root, led, embed=emb, profile_path=str(tmp_path / "none.json"), log_path=log) == 0
    assert emb.asked == []


def test_the_report_counts_assign_abstain_and_agreement_with_the_owner(tmp_path):
    root, led, prof, log, emb = _shadow_world(tmp_path)
    voiceprint.shadow(root, led, embed=emb, profile_path=prof, log_path=log)
    c = sqlite3.connect(led)
    c.execute("INSERT INTO voice_requests VALUES (?,?,?)", ("pocket:r-a", "applied", json.dumps(["SPEAKER_01"])))
    c.commit()
    c.close()
    r = voiceprint.report(root, led, log_path=log)
    assert r["scored"] == 2 and r["assigned"] == 1 and r["abstained"] == 1
    assert r["owner_confirmed"] == 1 and r["agreed"] == 0 and r["disagreed"] == 1
    assert r["disagreements"] == [{"call_id": "pocket:r-a", "assigned": "SPEAKER_00", "owner": ["SPEAKER_01"]}]


def test_malformed_recordings_and_answers_are_skipped_not_fatal(tmp_path):
    root = str(tmp_path / "rec")
    _recording(root, "edited", "r-edited", [OWNER, "Dana Reyes"], owner_edited=True)
    os.makedirs(os.path.join(root, "null-meta"))
    open(os.path.join(root, "null-meta", "meta.json"), "w").write("null")
    bad = _recording(root, "bad-segments", "r-bad", [OWNER], owner_edited=True)
    json.dump({"transcriptSegments": [None, {"speaker": OWNER, "start": "x", "end": 9}]},
              open(os.path.join(bad, "transcript.json"), "w"))
    led = str(tmp_path / "ledger.db")
    _ledger(led, answers=[("pocket:r-edited", "applied", "null"), ("pocket:r-bad", "applied", "{}")])
    assert [c["ref"] for c in voiceprint.confirmed(root, led)] == ["edited"]


def test_one_recording_the_embedder_fails_on_is_logged_once_and_the_rest_still_score(tmp_path):
    root, led, prof, log, emb = _shadow_world(tmp_path)

    def flaky(rec_dir, clips):
        if os.path.basename(rec_dir) == "call-b":
            raise RuntimeError("voice_embed rc=137")
        return emb(rec_dir, clips)
    assert voiceprint.shadow(root, led, embed=flaky, profile_path=prof, log_path=log) == 2
    assert voiceprint.shadow(root, led, embed=flaky, profile_path=prof, log_path=log) == 0   # no retry loop
    rows = {r["call_id"]: r for r in map(json.loads, open(log))}
    assert rows["pocket:r-b"]["decision"] == "error" and "137" in rows["pocket:r-b"]["error"]
    assert rows["pocket:r-a"]["decision"] == "assign"
    r = voiceprint.report(root, led, log_path=log)
    assert r["scored"] == 1 and r["errors"] == 1


def test_the_decision_uses_unrounded_scores_and_skips_non_finite_ones(tmp_path):
    root, led, prof, log, _ = _shadow_world(tmp_path)
    just_under = [0.69996, (1 - 0.69996 ** 2) ** 0.5]
    emb = _embedder({"call-a": {"SPEAKER_00": just_under, "SPEAKER_01": OTHER_VEC},
                     "call-b": {"SPEAKER_00": [float("nan"), 0.0], "SPEAKER_01": OTHER_VEC}})
    voiceprint.shadow(root, led, embed=emb, profile_path=prof, log_path=log)
    rows = {r["call_id"]: r for r in map(json.loads, open(log))}
    assert rows["pocket:r-a"]["decision"] == "abstain" and rows["pocket:r-a"]["reason"] == "below_threshold"
    assert "SPEAKER_00" not in rows["pocket:r-b"]["scores"]


def test_a_null_call_id_or_a_non_string_recording_id_is_skipped(tmp_path):
    root, led, prof, log, emb = _shadow_world(tmp_path)
    d = os.path.join(root, "odd-id")
    os.makedirs(d)
    json.dump({"recording_id": ["bad"]}, open(os.path.join(d, "meta.json"), "w"))
    open(os.path.join(d, "audio.m4a"), "wb").close()
    c = sqlite3.connect(led)
    c.execute("INSERT INTO calls VALUES (NULL, 'h9', 'recorded', '2026-12-22T00:00:00Z')")
    c.commit()
    c.close()
    assert voiceprint.shadow(root, led, embed=emb, profile_path=prof, log_path=log) == 2
    assert voiceprint.report(root, led, log_path=log)["scored"] == 2


def test_odd_field_types_in_one_recording_never_stop_the_others(tmp_path):
    root = str(tmp_path / "rec")
    _recording(root, "edited", "r-edited", [OWNER, "Dana Reyes"], owner_edited=True)
    odd = _recording(root, "odd-speaker", "r-odd", [OWNER], owner_edited=True)
    json.dump({"transcriptSegments": [{"speaker": ["A"], "start": 0, "end": 10},
                                      {"speaker": OWNER, "start": 0, "end": 20}]},
              open(os.path.join(odd, "transcript.json"), "w"))
    num = _recording(root, "numeric-date", "r-num", [OWNER, "Dana Reyes"], owner_edited=True)
    meta = json.load(open(os.path.join(num, "meta.json")))
    meta["created_at"] = 1796000000
    json.dump(meta, open(os.path.join(num, "meta.json"), "w"))
    led = str(tmp_path / "ledger.db")
    _ledger(led)
    assert sorted(c["ref"] for c in voiceprint.confirmed(root, led)) == ["edited", "numeric-date", "odd-speaker"]


def test_text_transcript_recordings_enroll_and_score(tmp_path):
    root = str(tmp_path / "rec")
    _recording(root, "edited", "r-edited", [OWNER, "Dana Reyes"], owner_edited=True, text=True)
    _recording(root, "call-t", "r-t", ["SPEAKER_00", "SPEAKER_01"], text=True)
    led = str(tmp_path / "ledger.db")
    _ledger(led, calls=[("pocket:r-t", "h1", "recorded", "2026-12-20T00:00:00Z")])
    emb = _embedder({"edited": {OWNER: OWNER_VEC}, "call-t": {"SPEAKER_00": OWNER_VEC, "SPEAKER_01": OTHER_VEC}})
    prof, log = str(tmp_path / "profile.json"), str(tmp_path / "shadow.jsonl")
    assert voiceprint.enroll(root, led, embed=emb, profile_path=prof) == 1
    assert voiceprint.shadow(root, led, embed=emb, profile_path=prof, log_path=log) == 1
    row = json.loads(open(log).read())
    assert row["decision"] == "assign" and row["label"] == "SPEAKER_00"


def test_a_call_with_no_scorable_voice_is_logged_without_starting_the_embedder(tmp_path):
    root = str(tmp_path / "rec")
    d = _recording(root, "tiny", "r-tiny", ["SPEAKER_00"])
    json.dump({"recordingId": "r-tiny", "transcriptSegments": [{"speaker": "A", "start": 0, "end": 3}]},
              open(os.path.join(d, "transcript.json"), "w"))
    led = str(tmp_path / "ledger.db")
    _ledger(led, calls=[("pocket:r-tiny", "h1", "recorded", "2026-12-20T00:00:00Z")])
    prof = voiceprint.Profile(str(tmp_path / "profile.json"))
    prof.add("enrolled", "2026-11-01T00:00:00Z", OWNER_VEC)
    prof.save()
    emb, log = _embedder({}), str(tmp_path / "shadow.jsonl")
    assert voiceprint.shadow(root, led, embed=emb, profile_path=str(tmp_path / "profile.json"), log_path=log) == 1
    assert emb.asked == [] and json.loads(open(log).read())["reason"] == "no_voice"
