"""card_reply_guard (card guard v2): the hook NEVER blocks and never prints. A reply v1 would have refused (a card
reference with no full id, a short id) is logged, with whether v1 would have blocked and what it would have listed;
quiet, machine and off-topic replies are not even logged. The attach itself is the API's (services/card-attach.ts)."""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ENTRY = HERE.parent / "card_reply_guard.py"

MINE = "apr_1a2b3c4d_11112222"
MINE_OLD = "apr_0f0f0f0f_00001111"
OTHER = "apr_9e9e9e9e_33334444"
QNR = "qnr_5a5a5a5a_55556666"


def _mod():
    spec = importlib.util.spec_from_file_location("card_reply_guard", ENTRY)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _data(tmp_path):
    d = tmp_path / "data"
    (d / "state").mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(d / "state" / "tasks.db")
    c.execute("DROP TABLE IF EXISTS approval_requests")
    c.execute("CREATE TABLE approval_requests (id TEXT PRIMARY KEY, from_agent TEXT, question TEXT, status TEXT, "
              "created_at TEXT)")
    for cid, frm, q, st, at in ((MINE, "planner-g7", "Install build 412 now?", "pending", "2026-12-31T10:00:00Z"),
                                (MINE_OLD, "planner", "Merge #12?", "pending", "2026-12-30T10:00:00Z"),
                                (OTHER, "gm", "Pay the cloud bill?", "pending", "2026-12-31T11:00:00Z"),
                                ("apr_77777777_5", "planner", "Old question", "resumed", "2026-12-01T10:00:00Z")):
        c.execute("INSERT INTO approval_requests VALUES (?,?,?,?,?)", (cid, frm, q, st, at))
    c.execute("DROP TABLE IF EXISTS questionnaires")
    c.execute("CREATE TABLE questionnaires (id TEXT PRIMARY KEY, from_agent TEXT, title TEXT, status TEXT, "
              "created_at TEXT)")
    c.execute("INSERT INTO questionnaires VALUES (?,?,?,?,?)",
              (QNR, "planner", "Trip details", "pending", "2026-12-31T12:00:00Z"))
    c.commit()
    c.close()
    return d


def _env(d, tmp_path, seat="planner"):
    return {"ORCHESTRA_DIR": str(d), "CRG_SEAT": seat, "CRG_LOG": str(tmp_path / "guard.jsonl")}


def _logged(tmp_path):
    p = tmp_path / "guard.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def _transcript(tmp_path, opener, reply, name="t.jsonl"):
    p = tmp_path / name
    rows = [{"type": "user", "message": {"role": "user", "content": opener}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}}]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return str(p)


def _run(tmp_path, reply, opener="what's waiting on me?", seat="planner", **payload):
    d = _data(tmp_path)
    m = _mod()
    p = {"session_id": "s1", "last_assistant_message": reply,
         "transcript_path": _transcript(tmp_path, opener, reply), **payload}
    return m.run(p, env=_env(d, tmp_path, seat))


# Every reply the v1 guard refused, with what v1 listed: (reply, opener, seat, ids v1 put in its reason).
V1_BLOCKED = [
    ('There\'s an "Install now / Not yet" card on your phone and watch.', "what's waiting on me?", "planner",
     [QNR, MINE, MINE_OLD]),
    ("Its one decision is card **apr_9e9e9e9e**: the cloud bill.", "what's waiting on me?", "planner", [OTHER]),
    ("I left the card as it is.", "hi", "planner", [MINE]),
    ("Fill in qnr_5a5a5a5a when you can.", "what's waiting on me?", "planner", [QNR]),
    ("Your card is still waiting.", "continue, what's on my card?", "planner", [MINE]),
    ("Pushed ApprovalRow.tsx. Your card is still waiting.", "status?", "planner", [MINE]),
    ("The approval card asks whether to accept the 12% margin.", "status?", "planner", [MINE]),
    ("Your card's waiting on your phone.", "status?", "planner", [MINE]),
]


def test_no_input_v1_refused_is_blocked_now_each_is_logged(tmp_path):
    for i, (reply, opener, seat, ids) in enumerate(V1_BLOCKED):
        case = tmp_path / f"c{i}"
        case.mkdir()
        assert _run(case, reply, opener=opener, seat=seat) is None, reply
        rows = _logged(case)
        assert len(rows) == 1, reply
        r = rows[0]
        assert r["would_block"] is True and r["session"] == "s1" and r["seat"] == seat, reply
        for cid in ids:
            assert cid in r["listed"], (reply, cid)


def test_v1_listing_rules_still_hold_in_the_log(tmp_path):
    _run(tmp_path, 'There\'s an "Install now / Not yet" card on your phone and watch.')
    r = _logged(tmp_path)[0]
    assert r["listed"].index(QNR) < r["listed"].index(MINE) < r["listed"].index(MINE_OLD)   # newest first
    assert OTHER not in r["listed"] and "apr_77777777_5" not in r["listed"]   # another seat's / answered: never
    assert "card on your phone" in r["sentence"]


def test_a_short_id_is_logged_with_its_full_id(tmp_path):
    _run(tmp_path, "Its one decision is card **apr_9e9e9e9e**: the cloud bill.")
    r = _logged(tmp_path)[0]
    assert r["short_ids"] == ["apr_9e9e9e9e"] and r["listed"] == [OTHER]


def test_not_flagged_is_not_logged(tmp_path):
    for reply in (f"Your card {MINE} is waiting on your phone.", f"The card {OTHER} is gm's bill.",
                  f"apr_9e9e9e9e (full id {OTHER}) is the bill.", "Your card is still waiting.\n\n⤷ quiet",
                  "Your card is still waiting.\n\n⤷ continuing", '[{"agent":"gm","summary":"hold until the card"}]',
                  "What it finds will come back to you on a card.",
                  "Nothing on the card has been touched; the copy to the SSD is verified.",
                  "The payment setup didn't finish, for example a credit card that didn't verify.",
                  "The status chip wraps so the cards start at different heights.", "The card edge now lines up.",
                  "Fixed the card chip so it wraps at 390 px.", "Done.\n```\napprove the card\n```",
                  "Done.\n> tap Approve on the card", "Fixed the card's border radius in ApprovalRow.",
                  "The approval card now wraps at 390px.", "Added a card to the board for the launch.",
                  "Tests pass; pushed."):
        assert _run(tmp_path, reply) is None
    for opener in ("[MSG from gm | high] (sent 0m ago) review this", "<task-notification>\n<task-id>x</task-id>",
                   "continue"):
        assert _run(tmp_path, "Your card is still waiting.", opener=opener) is None
    assert _logged(tmp_path) == []


def test_no_card_waiting_is_logged_as_not_blocking(tmp_path):
    assert _run(tmp_path, "The approval card is retired.", seat="newcomer") is None
    r = _logged(tmp_path)[0]
    assert r["would_block"] is False and r["listed"] == []


def test_another_hooks_block_being_answered_is_not_logged(tmp_path):
    assert _run(tmp_path, "Your card is still waiting.", stop_hook_active=True) is None
    assert _logged(tmp_path) == []


def test_the_deployed_form_prints_nothing_and_exits_0(tmp_path):
    d = _data(tmp_path)
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    env.update(_env(d, tmp_path))
    for i, (reply, opener, _seat, _ids) in enumerate(V1_BLOCKED):
        payload = {"session_id": f"s{i}", "last_assistant_message": reply,
                   "transcript_path": _transcript(tmp_path, opener, reply, name=f"t{i}.jsonl")}
        r = subprocess.run([sys.executable, str(ENTRY)], input=json.dumps(payload), capture_output=True, text=True,
                           env=env, timeout=30)
        assert r.returncode == 0 and r.stdout == "" and r.stderr == "", reply
    assert len(_logged(tmp_path)) == len(V1_BLOCKED)


def test_no_code_path_returns_or_prints_a_block(tmp_path, monkeypatch, capsys):
    """Every branch, every failure: run() is None and main() prints nothing (the DB gone, a bad registry, a throw)."""
    d = _data(tmp_path)
    m = _mod()
    (d / "registry.json").write_text(json.dumps({"agents": ["planner"]}))
    env = _env(d, tmp_path)
    for reply, opener, _seat, _ids in V1_BLOCKED:
        p = {"session_id": "s1", "last_assistant_message": reply, "transcript_path": _transcript(tmp_path, opener, reply)}
        assert m.run(p, env=env) is None
        assert m.run({"session_id": "s1", "transcript_path": p["transcript_path"]}, env=env) is None   # transcript read
        assert m.run(p, env={"ORCHESTRA_DIR": str(tmp_path / "nowhere"), "CRG_SEAT": "planner",
                             "CRG_LOG": str(tmp_path / "x.jsonl")}) is None
        monkeypatch.setattr(m, "_would_block", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
        assert m.run(p, env=env) is None
        monkeypatch.undo()
        monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps(p)))
        monkeypatch.setenv("ORCHESTRA_DIR", str(d))
        monkeypatch.setenv("CRG_SEAT", "planner")
        monkeypatch.setenv("CRG_LOG", str(tmp_path / "main.jsonl"))
        assert m.main() == 0
        monkeypatch.undo()
    out = capsys.readouterr()
    assert out.out == ""
    src = ENTRY.read_text()
    assert '"block"' not in src and "'block'" not in src        # no block decision anywhere in the hook


def test_the_seat_resolves_through_the_registry(tmp_path):
    d = _data(tmp_path)
    (d / "registry.json").write_text(json.dumps({"agents": {
        "planner": {"tmux_session": "plan-pane", "lineage_root": "planner"}}}))
    reply = "Your card is still waiting."
    assert _mod().run({"session_id": "s1", "last_assistant_message": reply,
                       "transcript_path": _transcript(tmp_path, "status?", reply)},
                      env=_env(d, tmp_path, seat="plan-pane")) is None
    assert MINE in _logged(tmp_path)[0]["listed"]


def test_a_predecessor_under_another_name_counts_as_the_seat(tmp_path):
    d = _data(tmp_path)
    c = sqlite3.connect(d / "state" / "tasks.db")
    c.execute("INSERT INTO approval_requests VALUES (?,?,?,?,?)",
              ("apr_dddddddd_7", "dev17", "Old dev card", "pending", "2026-12-31T13:00:00Z"))
    c.commit(); c.close()
    (d / "registry.json").write_text(json.dumps({"agents": {"dev17": {"succeeded_by": "dev18"}, "dev18": {}}}))
    assert _mod().run({"session_id": "s1", "last_assistant_message": "Your card is still waiting.",
                       "transcript_path": _transcript(tmp_path, "status?", "x")},
                      env=_env(d, tmp_path, seat="dev18")) is None
    assert "apr_dddddddd_7" in _logged(tmp_path)[0]["listed"]


def test_no_card_reference_never_reads_the_transcript(tmp_path):
    d = _data(tmp_path)
    m = _mod()
    calls = []
    real = m._read_turn
    m._read_turn = lambda path: calls.append(path) or real(path)
    assert m.run({"session_id": "s1", "last_assistant_message": "Tests pass; pushed.",
                  "transcript_path": "/nonexistent"}, env=_env(d, tmp_path)) is None
    assert calls == []


# ---- the Now tray's words for cards are not one decision (#1044; the tripwire's false positives) ----------------

@pytest.mark.parametrize("reply", [
    "The tray shows Cards waiting (120) under the person rows.",
    "Cards waiting 120 now, down from 138.",
    "Cards waiting (126) is off the badge.",
    "The card tray now shows one row per person.",
    "Answering follows the card rule.",
    "It's in the queue after the card links and the per-agent calls fix.",
    "Pending cards went from 138 to 126 after the fold.",
    "The Rowan person card is pending under his row.",
    "The person row's card is pending under his name.",
    "The card feed is waiting on the next refresh.",
    "The card fold is pending until the tray rebuilds.",
    "Pending cards dropped to 108 after the fold.",
])
def test_tray_words_for_cards_are_not_flagged(tmp_path, reply):
    assert _run(tmp_path, reply) is None
    assert _logged(tmp_path) == []


@pytest.mark.parametrize("reply", [
    "Your card is still waiting on your phone.",
    "You have 3 cards waiting for you.",
    "The approval card is pending.",
    "The card went to your phone.",
    "Your card went to the Approvals tab.",
])
def test_a_real_card_reference_is_still_flagged(tmp_path, reply):
    assert _run(tmp_path, reply) is None
    assert len(_logged(tmp_path)) == 1


def test_the_log_keeps_seven_days_only(tmp_path):
    """gm condition (c): the log holds reply sentences, so a row older than 7 days is dropped on the next write."""
    log = tmp_path / "guard.jsonl"
    now = time.time()
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 9 * 86400))
    recent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 86400))
    log.write_text(json.dumps({"ts": old, "sentence": "old"}) + "\n" + json.dumps({"ts": recent, "sentence": "recent"}) + "\n")
    assert _run(tmp_path, "Your card is still waiting.", opener="status?") is None
    rows = _logged(tmp_path)
    assert [r["sentence"] for r in rows][:1] == ["recent"] and len(rows) == 2
    assert not any(r["sentence"] == "old" for r in rows)


def test_a_log_with_nothing_old_is_not_rewritten(tmp_path):
    log = tmp_path / "guard.jsonl"
    recent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
    log.write_text(json.dumps({"ts": recent, "sentence": "recent"}) + "\n")
    ino = os.stat(log).st_ino
    _run(tmp_path, "Your card is still waiting.", opener="status?")
    assert os.stat(log).st_ino == ino and len(_logged(tmp_path)) == 2


def test_a_row_just_past_seven_days_waits_for_the_daily_prune(tmp_path):
    """Review r1 M2: the rewrite waits until the oldest row is a day past 7 days, so it runs about daily, not on
    every write once the log is a week old."""
    log = tmp_path / "guard.jsonl"
    edge = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7 * 86400 - 3600))
    log.write_text(json.dumps({"ts": edge, "sentence": "edge"}) + "\n")
    ino = os.stat(log).st_ino
    _run(tmp_path, "Your card is still waiting.", opener="status?")
    assert os.stat(log).st_ino == ino and _logged(tmp_path)[0]["sentence"] == "edge"
