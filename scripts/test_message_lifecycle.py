"""The message lifecycle store (completion supervisor P0): one row per message, aliases never mint twice, legal moves
only, one resume budget that two voices cannot both spend, a fenced give-back, and no words in the file.
Temp data dirs only."""
import multiprocessing
import os
import sqlite3
import stat

import pytest

import message_lifecycle as ML


def test_mint_once_and_aliases_link_to_the_same_row(tmp_path):
    mid, created = ML.mint(tmp_path, "seat-a", by="gateway", surface="web", actor="person",
                           session="s1", aliases=["gw-1"], now=100.0)
    assert created and ML.valid_mid(mid)
    # the held paste later carries the gateway id plus its own msg_ id: same row, one more alias
    again, created2 = ML.mint(tmp_path, "seat-a", by="router", aliases=["msg_9", "gw-1"], now=101.0)
    assert (again, created2) == (mid, False)
    assert ML.mid_for(tmp_path, "msg_9") == mid
    assert [h["to_state"] for h in ML.history(tmp_path, mid)] == ["received"]


def test_the_file_is_private(tmp_path):
    ML.mint(tmp_path, "seat-a", by="t", aliases=["a"])
    assert stat.S_IMODE(os.stat(ML.db_path(tmp_path)).st_mode) == 0o600


def test_legal_moves_only_and_terminal_is_final(tmp_path):
    mid, _ = ML.mint(tmp_path, "seat-a", by="t", now=1.0)
    assert ML.transition(tmp_path, mid, "acknowledged", by="t", acked_by="agent", now=2.0) == "received"
    assert ML.transition(tmp_path, mid, "working", by="t", last_step="running a command", now=3.0) == "acknowledged"
    assert ML.transition(tmp_path, mid, "read", by="t") is None          # backwards: refused, nothing written
    assert ML.transition(tmp_path, mid, "answered", by="t", now=4.0) == "working"
    assert ML.transition(tmp_path, mid, "failed", by="t") is None        # terminal
    row = ML.get(tmp_path, mid)
    assert (row["state"], row["acked_by"], row["last_step"], row["answered_at"]) == \
        ("answered", "agent", "running a command", 4.0)
    assert [h["to_state"] for h in ML.history(tmp_path, mid)] == ["received", "acknowledged", "working", "answered"]
    assert ML.open_rows(tmp_path) == []


def test_no_words_reach_the_store(tmp_path):
    mid, _ = ML.mint(tmp_path, "seat-a", by="t")
    with pytest.raises(ML.LifecycleError):
        ML.transition(tmp_path, mid, "working", by="t", evidence={"said": "fix the header margin please"})
    with pytest.raises(ML.LifecycleError):
        ML.transition(tmp_path, mid, "working", by="t", last_step="Edit: Header.swift")
    with pytest.raises(ML.LifecycleError):
        ML.transition(tmp_path, mid, "failed", by="t", reason="it stopped while fixing the header")
    assert ML.transition(tmp_path, mid, "working", by="t", evidence={"uuid": "5f8da578-8c35", "offset": 1326}) \
        == "received"
    # no column can hold a message: the schema has no text/body field
    cols = {r[1] for r in sqlite3.connect(ML.db_path(tmp_path)).execute("PRAGMA table_info(messages)")}
    assert not cols & {"text", "body", "words", "ask_summary"}


def test_step_labels_are_closed_words():
    assert ML.step_for_tool("Bash") == "running a command"
    assert ML.step_for_tool("Edit") == "editing a file"
    assert ML.step_for_tool("mcp__anything") == "thinking"
    assert all(ML.step_for_tool(t) in ML.LAST_STEPS for t in ("Read", "Grep", "Write", "weird"))


def test_one_resume_budget_two_voices(tmp_path):
    mid, _ = ML.mint(tmp_path, "seat-a", by="t")
    assert ML.spend_resume(tmp_path, mid, "att-headless", by="seat_supervisor") is True
    assert ML.spend_resume(tmp_path, mid, "att-wake", by="promote") is False      # the loser stays silent
    assert ML.note_sent(tmp_path, mid, "att-wake", by="promote") is False          # not its attempt
    assert ML.note_sent(tmp_path, mid, "att-headless", by="seat_supervisor") is True
    assert ML.get(tmp_path, mid)["attempt_id"] == "att-headless"


def _race(args):
    d, mid, n = args
    return ML.spend_resume(d, mid, f"att-{n}", by=f"voice-{n}")


def test_concurrent_voices_exactly_one_wins(tmp_path):
    mid, _ = ML.mint(tmp_path, "seat-a", by="t")
    with multiprocessing.get_context("fork").Pool(6) as pool:
        won = pool.map(_race, [(str(tmp_path), mid, n) for n in range(12)])
    assert won.count(True) == 1


def test_give_back_is_fenced_once_and_only_for_its_attempt(tmp_path):
    mid, _ = ML.mint(tmp_path, "seat-a", by="t")
    assert ML.spend_resume(tmp_path, mid, "att-1", by="wake")
    ML.note_sent(tmp_path, mid, "att-1", by="wake")
    assert ML.give_back(tmp_path, mid, "att-1", by="sup", limit_fence_ok=False) is False   # weekly/stale/mismatch
    assert ML.give_back(tmp_path, mid, "att-other", by="sup", limit_fence_ok=True) is False
    assert ML.give_back(tmp_path, mid, "att-1", by="sup", limit_fence_ok=True) is True
    row = ML.get(tmp_path, mid)
    assert (row["resume_count"], row["giveback_count"], row["attempt_id"], row["resume_sent_at"]) == (0, 1, None, None)
    # the reset resume spends again; a second give-back is never allowed
    assert ML.spend_resume(tmp_path, mid, "att-2", by="sup")
    assert ML.give_back(tmp_path, mid, "att-2", by="sup", limit_fence_ok=True) is False
    # a re-read of the first limit ending cannot clear the new spend
    assert ML.give_back(tmp_path, mid, "att-1", by="sup", limit_fence_ok=True) is False
    assert ML.get(tmp_path, mid)["resume_count"] == 1
    kinds = [h["to_state"] for h in ML.history(tmp_path, mid)]
    assert kinds.count("resume_spent") == 2 and kinds.count("resume_given_back") == 1
