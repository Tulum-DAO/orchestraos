"""card_reply_guard: a final reply that refers to a card must name its full id (the id is what renders the
answerable chip); a short id is expanded; quiet, machine and off-topic replies pass; the seat can decline once."""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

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
    return {"ORCHESTRA_DIR": str(d), "CRG_SEAT": seat, "CRG_STATE_DIR": str(tmp_path / "guard-state")}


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


def test_a_card_reference_without_an_id_is_refused_with_the_seats_cards_newest_first(tmp_path):
    out = _run(tmp_path, 'There\'s an "Install now / Not yet" card on your phone and watch.')
    assert out and out["decision"] == "block" and "[CARD-ID]" in out["reason"]
    r = out["reason"]
    assert MINE in r and MINE_OLD in r and r.index(MINE) < r.index(MINE_OLD)    # own cards, any generation
    assert OTHER not in r                                                        # another seat's card: not attached
    assert "apr_77777777_5" not in r                                             # answered cards are not listed
    assert "approval.py pending --grep" in r                                     # the lookup for another seat's card
    assert QNR in r and r.index(QNR) < r.index(MINE)                             # questionnaires too, by time


def test_a_full_id_passes(tmp_path):
    assert _run(tmp_path, f"Your card {MINE} is waiting on your phone.") is None
    assert _run(tmp_path, f"The card {OTHER} is gm's bill.") is None             # any author's id renders the chip


def test_a_short_id_is_expanded_to_the_full_one(tmp_path):
    out = _run(tmp_path, "Its one decision is card **apr_9e9e9e9e**: the cloud bill.")
    assert out and OTHER in out["reason"] and "SHORT id" in out["reason"]


def test_short_and_full_of_the_same_card_pass(tmp_path):
    assert _run(tmp_path, f"apr_9e9e9e9e (full id {OTHER}) is the bill.") is None


def test_no_card_waiting_means_nothing_to_name(tmp_path):
    assert _run(tmp_path, "The approval card is retired.", seat="newcomer") is None


def test_quiet_ack_and_machine_turns_pass(tmp_path):
    ref = "Your card is still waiting."
    assert _run(tmp_path, ref + "\n\n⤷ quiet") is None
    assert _run(tmp_path, ref + "\n\n⤷ continuing") is None
    assert _run(tmp_path, ref, opener="[MSG from gm | high] (sent 0m ago) review this") is None
    assert _run(tmp_path, ref, opener="<task-notification>\n<task-id>x</task-id>") is None
    assert _run(tmp_path, '[{"agent":"gm","summary":"hold until the card is approved"}]') is None


def test_future_cards_other_cards_code_and_quotes_pass(tmp_path):
    assert _run(tmp_path, "What it finds will come back to you on a card.") is None
    assert _run(tmp_path, "Nothing on the card has been touched; the copy to the SSD is verified.") is None
    assert _run(tmp_path, "The payment setup didn't finish, for example a credit card that didn't verify.") is None
    assert _run(tmp_path, "The status chip wraps so the cards start at different heights.") is None
    assert _run(tmp_path, "The card edge now lines up with the map.") is None
    assert _run(tmp_path, "Fixed the card chip so it wraps at 390 px.") is None
    assert _run(tmp_path, "Done.\n```\napprove the card\n```") is None
    assert _run(tmp_path, "Done.\n> tap Approve on the card") is None


def test_a_declined_block_snoozes_the_session(tmp_path):
    d = _data(tmp_path)
    m = _mod()
    env = _env(d, tmp_path)
    reply = "I left the card as it is."
    p = {"session_id": "s1", "last_assistant_message": reply, "transcript_path": _transcript(tmp_path, "hi", reply)}
    assert m.run(p, env=env, now=1000)                                           # blocked once
    # the CLI writes the block's reason as the next user row: the answering reply's opener is the feedback
    answer = {"session_id": "s1", "stop_hook_active": True, "last_assistant_message": "⤷ quiet",
              "transcript_path": _transcript(tmp_path, "Stop hook feedback:\n[CARD-ID] Name the card", "⤷ quiet",
                                             name="answer.jsonl")}
    assert m.run(answer, env=env, now=1010) is None                              # ⤷ quiet alone: meant no card
    assert m.run(p, env=env, now=1100) is None                                   # snoozed
    assert m.run(p, env=env, now=1000 + 10 + m.SNOOZE_S + 1)                     # snooze over


def test_the_answer_with_the_id_does_not_snooze(tmp_path):
    d = _data(tmp_path)
    m = _mod()
    env = _env(d, tmp_path)
    reply = "I left the card as it is."
    p = {"session_id": "s1", "last_assistant_message": reply, "transcript_path": _transcript(tmp_path, "hi", reply)}
    assert m.run(p, env=env, now=1000)
    fixed = f"I left the card {MINE} as it is."
    assert m.run(dict(p, stop_hook_active=True, last_assistant_message=fixed), env=env, now=1010) is None
    assert m.run(p, env=env, now=1100)                                           # not snoozed: it named the card


def test_transcript_fallback_and_fail_open(tmp_path):
    d = _data(tmp_path)
    m = _mod()
    reply = "Your card is still waiting."
    out = m.run({"session_id": "s1", "transcript_path": _transcript(tmp_path, "status?", reply)},
                env=_env(d, tmp_path))
    assert out and MINE in out["reason"]
    assert m.run({"session_id": "s1", "last_assistant_message": reply},
                 env={"ORCHESTRA_DIR": str(tmp_path / "nowhere"), "CRG_SEAT": "planner",
                      "CRG_STATE_DIR": str(tmp_path / "gs")}) is None


def test_the_deployed_form_prints_the_block_json(tmp_path):
    d = _data(tmp_path)
    reply = "Your card is still waiting."
    payload = {"session_id": "s9", "last_assistant_message": reply,
               "transcript_path": _transcript(tmp_path, "status?", reply)}
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    env.update(_env(d, tmp_path))
    r = subprocess.run([sys.executable, str(ENTRY)], input=json.dumps(payload), capture_output=True, text=True,
                       env=env, timeout=30)
    assert r.returncode == 0
    out = json.loads(r.stdout)
    assert out["decision"] == "block" and MINE in out["reason"]


def test_short_questionnaire_id_is_expanded(tmp_path):
    out = _run(tmp_path, "Fill in qnr_5a5a5a5a when you can.")
    assert out and QNR in out["reason"]


def test_ui_work_on_the_card_passes(tmp_path):
    assert _run(tmp_path, "Fixed the card's border radius in ApprovalRow.") is None
    assert _run(tmp_path, "The approval card now wraps at 390px.") is None
    assert _run(tmp_path, "Added a card to the board for the launch.") is None


def test_a_human_prompt_starting_with_continue_is_not_exempt(tmp_path):
    assert _run(tmp_path, "Your card is still waiting.", opener="continue, what's on my card?")
    assert _run(tmp_path, "Your card is still waiting.", opener="continue") is None   # the ack marker's injection


def test_another_hooks_block_after_a_fixed_reply_does_not_snooze(tmp_path):
    d = _data(tmp_path)
    m = _mod()
    env = _env(d, tmp_path)
    reply = "I left the card as it is."
    p = {"session_id": "s1", "last_assistant_message": reply, "transcript_path": _transcript(tmp_path, "hi", reply)}
    assert m.run(p, env=env, now=1000)
    fixed = f"I left the card {MINE} as it is."
    assert m.run(dict(p, stop_hook_active=True, last_assistant_message=fixed), env=env, now=1010) is None
    # the mail digest blocks the next stop; its answer names no card id
    assert m.run(dict(p, stop_hook_active=True, last_assistant_message="Mail read."), env=env, now=1020) is None
    assert m.run(p, env=env, now=1100)                                           # still guarded, not snoozed


def test_the_seat_resolves_through_the_registry(tmp_path):
    d = _data(tmp_path)
    (d / "registry.json").write_text(json.dumps({"agents": {
        "planner": {"tmux_session": "plan-pane", "lineage_root": "planner"}}}))
    m = _mod()
    reply = "Your card is still waiting."
    out = m.run({"session_id": "s1", "last_assistant_message": reply,
                 "transcript_path": _transcript(tmp_path, "status?", reply)}, env=_env(d, tmp_path, seat="plan-pane"))
    assert out and MINE in out["reason"]


def test_no_card_reference_never_reads_the_transcript(tmp_path):
    d = _data(tmp_path)
    m = _mod()
    calls = []
    real = m._read_turn
    m._read_turn = lambda path: calls.append(path) or real(path)
    assert m.run({"session_id": "s1", "last_assistant_message": "Tests pass; pushed.",
                  "transcript_path": "/nonexistent"}, env=_env(d, tmp_path)) is None
    assert calls == []


def test_a_ui_word_elsewhere_in_the_reply_does_not_hide_a_card(tmp_path):
    assert _run(tmp_path, "Pushed ApprovalRow.tsx. Your card is still waiting.")
    assert _run(tmp_path, "The approval card asks whether to accept the 12% margin.")
    assert _run(tmp_path, "Your card's waiting on your phone.")


def test_an_empty_answer_to_the_block_settles_it(tmp_path):
    d = _data(tmp_path)
    m = _mod()
    env = _env(d, tmp_path)
    reply = "I left the card as it is."
    p = {"session_id": "s1", "last_assistant_message": reply, "transcript_path": _transcript(tmp_path, "hi", reply)}
    assert m.run(p, env=env, now=1000)
    assert m.run(dict(p, stop_hook_active=True, last_assistant_message=""), env=env, now=1010) is None
    assert m.run(dict(p, last_assistant_message="Tests pass."), env=env, now=1020) is None     # ordinary turn
    assert m.run(dict(p, stop_hook_active=True, last_assistant_message="Mail read."), env=env, now=1030) is None
    assert m.run(p, env=env, now=1100)                                           # not snoozed


def test_a_malformed_registry_keeps_the_guard_on(tmp_path):
    d = _data(tmp_path)
    (d / "registry.json").write_text(json.dumps({"agents": ["planner"]}))
    assert _mod().run({"session_id": "s1", "last_assistant_message": "Your card is still waiting.",
                       "transcript_path": _transcript(tmp_path, "status?", "x")}, env=_env(d, tmp_path))
    (d / "registry.json").write_text(json.dumps({"agents": {"planner": {"succeeded_by": ["x"]}, "y": 3}}))
    assert _mod().run({"session_id": "s2", "last_assistant_message": "Your card is still waiting.",
                       "transcript_path": _transcript(tmp_path, "status?", "x")}, env=_env(d, tmp_path))


def test_a_predecessor_under_another_name_counts_as_the_seat(tmp_path):
    d = _data(tmp_path)
    c = sqlite3.connect(d / "state" / "tasks.db")
    c.execute("INSERT INTO approval_requests VALUES (?,?,?,?,?)",
              ("apr_dddddddd_7", "dev17", "Old dev card", "pending", "2026-12-31T13:00:00Z"))
    c.commit(); c.close()
    (d / "registry.json").write_text(json.dumps({"agents": {"dev17": {"succeeded_by": "dev18"}, "dev18": {}}}))
    out = _mod().run({"session_id": "s1", "last_assistant_message": "Your card is still waiting.",
                      "transcript_path": _transcript(tmp_path, "status?", "x")}, env=_env(d, tmp_path, seat="dev18"))
    assert out and "apr_dddddddd_7" in out["reason"]


def test_an_interrupted_block_is_settled_by_the_next_ordinary_turn(tmp_path):
    d = _data(tmp_path)
    m = _mod()
    env = _env(d, tmp_path)
    reply = "I left the card as it is."
    p = {"session_id": "s1", "last_assistant_message": reply, "transcript_path": _transcript(tmp_path, "hi", reply)}
    assert m.run(p, env=env, now=1000)                       # blocked; the operator interrupts, no answer runs
    assert m.run(dict(p, last_assistant_message="Tests pass."), env=env, now=1020) is None
    assert m.run(dict(p, stop_hook_active=True, last_assistant_message="Mail read."), env=env, now=1030) is None
    assert m.run(p, env=env, now=1100)                       # the mail digest's block did not snooze the guard


# ---- the block never asks for the reply again (gm msg_d69b9a96: Shaw saw an answer rendered twice) -------------

def test_the_block_never_asks_to_re_send_the_reply(tmp_path):
    out = _run(tmp_path, "Your card is still waiting.")
    reason = out["reason"]
    assert "re-send it unchanged" not in reason and "Re-send the reply" not in reason
    assert "NEVER re-send" in reason and "already on screen" in reason
    assert "`⤷ quiet` alone" in reason and "ONE short line" in reason


def test_a_short_id_block_never_asks_to_re_send_the_reply(tmp_path):
    reason = _run(tmp_path, "That's apr_1a2b3c4d, still open.")["reason"]
    assert "NEVER re-send" in reason and "re-send it unchanged" not in reason


def test_the_quiet_answer_to_a_block_renders_nothing_new(tmp_path):
    """The declining answer is the quiet marker alone: the guard lets it through (no second block, no second
    bubble) and snoozes the session."""
    d = _data(tmp_path)
    m = _mod()
    env = _env(d, tmp_path)
    reply = "Your card is still waiting."
    p = {"session_id": "s1", "last_assistant_message": reply, "transcript_path": _transcript(tmp_path, "hi", reply)}
    assert m.run(p, env=env, now=1000)
    quiet = dict(p, stop_hook_active=True, last_assistant_message="⤷ quiet")
    assert m.run(quiet, env=env, now=1005) is None
    assert m.run(p, env=env, now=1100) is None                                   # snoozed


# ---- the Now tray's words for cards are not one decision (the tripwire's false positives) -------------------

import pytest  # noqa: E402


@pytest.mark.parametrize("reply", [
    "The tray shows Cards waiting (120) under the person rows.",
    "Cards waiting 120 now, down from 138.",
    "Cards waiting (126) is off the badge.",
    "The card tray now shows one row per person.",
    "Answering follows the card rule.",
    "It's in the queue after the card links and the per-agent calls fix.",
    "Pending cards went from 138 to 126 after the fold.",
    "The Glenn person card is pending under his row.",
    "The person row's card is pending under his name.",
    "The card feed is waiting on the next refresh.",
    "The card fold is pending until the tray rebuilds.",
    "Pending cards dropped to 108 after the fold.",
])
def test_tray_words_for_cards_pass(tmp_path, reply):
    assert _run(tmp_path, reply) is None


@pytest.mark.parametrize("reply", [
    "Your card is still waiting on your phone.",
    "You have 3 cards waiting for you.",
    "The approval card is pending.",
    "The card went to your phone.",
    "Your card went to the Approvals tab.",
])
def test_a_real_card_reference_is_still_caught(tmp_path, reply):
    assert _run(tmp_path, reply)
