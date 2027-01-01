"""card_reply_tripwire: counts operator-opened turns whose reply talks about a card with no full id (or a short id),
using the guard's own detection; mail, quiet and full-id replies are not misses; old turns are out of the window."""
import importlib.util
import json
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("card_reply_tripwire", os.path.join(HERE, "card_reply_tripwire.py"))
T = importlib.util.module_from_spec(spec)
spec.loader.exec_module(T)

NOW = time.time()


def _iso(age_s):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(NOW - age_s))


def _write(tmp_path, turns, name="s1.jsonl"):
    d = tmp_path / "projects" / "-home-x-repo"
    d.mkdir(parents=True, exist_ok=True)
    rows = []
    for opener, reply, age in turns:
        rows.append({"type": "user", "timestamp": _iso(age), "message": {"role": "user", "content": opener}})
        rows.append({"type": "assistant", "timestamp": _iso(age - 1),
                     "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}})
    (d / name).write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return str(tmp_path / "projects")


def test_misses_are_operator_turns_about_a_card_with_no_full_id(tmp_path):
    projects = _write(tmp_path, [
        ("is it waiting?", "Your card is still waiting on your phone.", 600),             # miss
        ("and the bill?", "Its one decision is card apr_9e9e9e9e: the bill.", 500),       # miss (short id)
        ("ok?", "Your card apr_1a2b3c4d_11112222 is waiting.", 400),                     # full id: fine
        ("[MSG from gm | high] x", "Your card is still waiting.", 300),                  # mail turn
        ("status", "Your card is still waiting.\n\n⤷ quiet", 200),                       # quiet turn
        ("You are right, is it waiting?", "Your card is still waiting.", 150),        # an operator line, not a brief
        ("old one", "Your card is still waiting.", 3 * 86400),                           # out of the window
    ])
    found = T.misses(projects, 24, now=NOW)
    assert [f["what"][:9] for f in found] == ["Your card", "short id ", "Your card"]
    assert "apr_9e9e9e9e" in found[1]["what"]
    text = T.report(found, 24)
    assert text.startswith("card reply tripwire: 3 miss(es)")


def test_no_miss_reports_zero(tmp_path):
    projects = _write(tmp_path, [("hi", "Tests pass.", 60)])
    assert T.misses(projects, 24, now=NOW) == []
    assert "0 miss(es)" in T.report([], 24)


def test_a_headless_brief_is_skipped_only_as_the_sessions_first_line(tmp_path):
    projects = _write(tmp_path, [("You are an independent code reviewer. Read-only.", "Your card is still waiting.", 300)],
                      name="review.jsonl")
    assert T.misses(projects, 24, now=NOW) == []


def test_a_message_with_an_attachment_opens_its_own_turn(tmp_path):
    d = tmp_path / "projects" / "-home-x-repo"
    d.mkdir(parents=True)
    rows = [{"type": "user", "timestamp": _iso(300), "message": {"role": "user", "content": "[MSG from gm | high] x"}},
            {"type": "assistant", "timestamp": _iso(299), "message": {"role": "assistant", "content": [{"type": "text", "text": "Hello."}]}},
            {"type": "user", "timestamp": _iso(200), "message": {"role": "user", "content": [
                {"type": "image", "source": {}}, {"type": "text", "text": "what about this card?"}]}},
            {"type": "assistant", "timestamp": _iso(199), "message": {"role": "assistant", "content": [{"type": "text", "text": "Your card is still waiting."}]}}]
    (d / "a.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    found = T.misses(str(tmp_path / "projects"), 24, now=NOW)
    assert len(found) == 1 and found[0]["what"].startswith("Your card")


# ---- the weekly card attach precision (card guard v2) -------------------------------------------------------------

import sqlite3  # noqa: E402

X, Y, Z = "apr_aaaaaaaa_1", "apr_bbbbbbbb_2", "apr_cccccccc_3"
Q = "qnr_dddddddd_4"


def _precision_fixture(tmp_path):
    t = NOW - 3600
    iso = lambda s: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(s))
    log = tmp_path / "card-attach.jsonl"
    rows = [
        # 1: attached X; the operator dismissed X afterwards -> dismissed
        {"ts": iso(t), "agent": "gm", "reply_uuid": "r1", "outcome": "attach", "reason": "attach", "card_id": X,
         "candidates": [X, Y], "model": "gpt-4.1-mini", "tokens_in": 500, "tokens_out": 20},
        # 2: attached Y; within the turn the operator answered Z (a candidate), not Y -> other-answered
        {"ts": iso(t + 100), "agent": "dev", "reply_uuid": "r2", "outcome": "attach", "reason": "attach", "card_id": Y,
         "candidates": [Y, Z], "model": "gpt-4.1-mini", "tokens_in": 400, "tokens_out": 18},
        # 3: attached the questionnaire Q, submitted by the operator -> a good attach (answered)
        {"ts": iso(t + 200), "agent": "pm", "reply_uuid": "r3", "outcome": "attach", "reason": "attach", "card_id": Q,
         "candidates": [Q, X], "model": "gemini-3.5-flash-lite", "tokens_in": 300, "tokens_out": 15},
        {"ts": iso(t + 300), "agent": "gm", "reply_uuid": "r4", "outcome": "skip", "reason": "model-null",
         "card_id": None, "candidates": [X], "model": "gpt-4.1-mini", "tokens_in": 450, "tokens_out": 12},
        {"ts": iso(t + 400), "agent": "gm", "reply_uuid": "r5", "outcome": "skip", "reason": "no-candidates"},
        {"ts": iso(t + 500), "agent": "gm", "reply_uuid": "r6", "outcome": "skip", "reason": "no-candidates"},
        {"ts": iso(t + 600), "agent": "gm", "reply_uuid": "r7", "outcome": "resolved", "reason": "short-id", "card_id": X},
        # out of the 7-day window
        {"ts": iso(NOW - 9 * 86400), "agent": "gm", "reply_uuid": "r0", "outcome": "attach", "card_id": Z,
         "candidates": [Z], "model": "gpt-4.1-mini", "tokens_in": 999, "tokens_out": 99},
    ]
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    db = tmp_path / "tasks.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE approval_requests (id TEXT, status TEXT, answered_at TEXT, discarded_at TEXT, "
              "answered_by TEXT)")
    c.execute("CREATE TABLE questionnaires (id TEXT, status TEXT, submitted_at TEXT, discarded_at TEXT)")
    c.executemany("INSERT INTO approval_requests VALUES (?,?,?,?,?)", [
        (X, "discarded", None, iso(t + 50).replace("Z", "+00:00"), "operator"),
        (Y, "pending", None, None, None),
        (Z, "resumed", iso(t + 160), None, "operator"),       # inside dev's turn (no later dev row: 30 min span)
    ])
    c.execute("INSERT INTO questionnaires VALUES (?,?,?,?)", (Q, "resumed", iso(t + 900), None))
    c.commit()
    c.close()
    return str(log), str(db)


def test_precision_counts_attaches_skips_dismissed_and_other_answered(tmp_path):
    log, db = _precision_fixture(tmp_path)
    p = T.precision(log, db, days=7, now=NOW)
    assert p["attaches"] == 3 and p["resolved"] == 1
    assert p["skips"] == {"no-candidates": 2, "model-null": 1}
    assert p["model_calls"] == 4 and p["tokens_in"] == 1650 and p["tokens_out"] == 65
    assert [a["card_id"] for a in p["dismissed"]] == [X]
    assert [(a["card_id"], a["other_card"]) for a in p["other"]] == [(Y, Z)]
    assert p["answered"] == 1                                   # Q, submitted by the operator
    assert p["suspect"] == 2 and abs(p["precision"] - 1 / 3) < 1e-9
    text = T.precision_report(p)
    assert "3 attached, precision 33%" in text and "dismissed: " in text and f"answered {Z}" in text


def test_other_answered_needs_the_same_turn_and_not_the_attached_card(tmp_path):
    log, db = _precision_fixture(tmp_path)
    c = sqlite3.connect(db)
    t = NOW - 3600
    # Z answered long after dev's turn (beyond the 30 min span): not "other answered"
    c.execute("UPDATE approval_requests SET answered_at=? WHERE id=?",
              (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t + 100 + 31 * 60)), Z))
    # X dismissed by an agent, not the operator: not a dismissal
    c.execute("UPDATE approval_requests SET answered_by='gm' WHERE id=?", (X,))
    c.commit()
    c.close()
    p = T.precision(log, db, days=7, now=NOW)
    assert p["dismissed"] == [] and p["other"] == [] and p["precision"] == 1.0


def test_no_attach_log_is_said(tmp_path):
    assert T.precision(str(tmp_path / "none.jsonl"), str(tmp_path / "none.db")) is None
    assert T.precision_report(None) == "card attach precision: no card attach log"


def test_the_digest_carries_the_hook_count_and_the_precision_section(tmp_path, capsys, monkeypatch):
    projects = _write(tmp_path, [("is it waiting?", "Your card is still waiting on your phone.", 600)])
    data = tmp_path / "data"
    (data / "logs").mkdir(parents=True)
    log, db = _precision_fixture(tmp_path)
    os.replace(log, data / "logs" / "card-attach.jsonl")
    (data / "logs" / "card-reply-guard.jsonl").write_text(
        json.dumps({"ts": _iso(60), "would_block": True}) + "\n" + json.dumps({"ts": _iso(120), "would_block": False}) + "\n")
    monkeypatch.setenv("APPROVAL_DB_PATH", db)
    assert T.main(["--projects", projects, "--data", str(data)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("card reply tripwire: 1 miss(es)")
    assert "the hook logged 2 flagged repl(ies), 1 v1 would have blocked" in out
    assert "card attach precision, last 7 days: 3 attached" in out


def test_answering_the_attached_card_too_is_not_other_answered(tmp_path):
    log, db = _precision_fixture(tmp_path)
    c = sqlite3.connect(db)
    t = NOW - 3600
    # dev's attached card Y is ALSO answered in the turn (after Z): the attach was right, Z was a second answer
    c.execute("UPDATE approval_requests SET answered_at=?, status='resumed', answered_by='operator' WHERE id=?",
              (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t + 170)), Y))
    c.commit()
    c.close()
    p = T.precision(log, db, days=7, now=NOW)
    # dev's attach (Y) is no longer "other answered"; gm's attach X now is (Y answered inside gm's turn, X dismissed)
    assert [(a["agent"], a["card_id"], a["other_card"]) for a in p["other"]] == [("gm", X, Y)]
    assert p["answered"] == 2


def test_the_headline_counts_right_and_missed(tmp_path):
    """gm msg_68c9713c (b): attached/right, skipped/missed. A skip is missed when the operator answered one of its
    candidates inside its turn (before the seat's next decision row, at most 30 min)."""
    log, db = _precision_fixture(tmp_path)
    p = T.precision(log, db, days=7, now=NOW)
    assert p["right"] == 1 and p["skipped"] == 1 and p["missed"] == []          # only r4 had candidates
    t = NOW - 3600
    c = sqlite3.connect(db)
    # X answered by the operator 50 s after gm's model-null skip (r4 at t+300; gm's next row r5 at t+400): missed
    c.execute("UPDATE approval_requests SET status='resumed', discarded_at=NULL, answered_at=? WHERE id=?",
              (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t + 350)), X))
    c.commit()
    c.close()
    p = T.precision(log, db, days=7, now=NOW)
    assert [(m["reply_uuid"], m["answered_card"]) for m in p["missed"]] == [("r4", X)]
    text = T.precision_report(p)
    assert text.splitlines()[0].endswith("attached 3 (right 2), skipped 1 (missed 1)")
    assert f"- missed: " in text and f"answered {X}" in text
    # answered AFTER the seat's next decision row (r5 at t+400): not this skip's turn
    c = sqlite3.connect(db)
    c.execute("UPDATE approval_requests SET answered_at=? WHERE id=?",
              (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t + 450)), X))
    c.commit()
    c.close()
    assert T.precision(log, db, days=7, now=NOW)["missed"] == []
