"""RED-first (call native-0471b8d5e301, 2026-12-08): Arturo said "I'm saving Sam Rivera's details there"
before any tool ran, and "I'm starting a seat called research-acme" 6 s after spawn_agent was refused; neither
happened. The progressive ("I'm saving", "I'm starting") was exempt from the claim gate as a read-back form. It is a
claim now, backed only by a tool of its class that succeeded; a start that names a seat needs spawn_agent itself."""
import json
import logging
import time

from services.arturo.native import claim_gate
from services.arturo.native import tools as ntools
from services.arturo.native.tests.test_native import _fleet, _tools

SAVING = ("Yep. So, I'm saving Sam Rivera's details there, and then a note about the weekly Mexico real "
          "estate intent audience opportunity.")
STARTING = ("Fair enough. By the way, I'm starting a seat called research-acme, and it's gonna find high confidence "
            "intent topics and a go-to-market strategy for Acme dot mx.")


def _streamed(line, backed):
    gate = claim_gate.ClaimGate(is_backed=backed)
    for w in line.split(" "):
        gate.feed_transcript(w + " ")
    return gate


def test_the_12_08_lines_are_claims_and_nothing_backs_them():
    for line in (SAVING, STARTING):
        assert _streamed(line, lambda k: False).blocked, line


def test_starting_a_seat_is_a_seat_claim():
    kinds = claim_gate.tag_seat(claim_gate.claim_kinds(STARTING), STARTING)
    assert ("action", "start", "seat") in kinds


def test_not_claims():
    for line in ("I'll start a seat called research-acme to find intent topics.",     # the read-back is the future
                 "I'm not saving that anywhere yet.", "I'm going to save his details.", "I'm about to start one.",
                 "I'm starting to think the deploy is stuck.", "I'm updating you on the build: it is red.",
                 "You're saying that even with pauses, I'm sending separate messages.",
                 "I see why I'm sending them twice.", "Should I start a seat for that?"):
        assert not _streamed(line, lambda k: False).blocked, line


def _ran(tmp_path, name, args, result=None):
    t, _ = _tools(tmp_path, spoken="I'll research Acme Mexico MLS for you",
                  **({} if result is None else {"reply": lambda n, a: result}))
    b = _fleet(t)
    since = time.time() - 1
    out = t.execute(b, "c1", name, json.dumps(args))
    return t, b, since, out


def test_a_save_that_ran_backs_im_saving(tmp_path):
    t, b, since, out = _ran(tmp_path, "remember_note", {"note": "Sam Rivera"}, "Noted and saved: Sam")
    assert out.get("ok") is True
    assert not _streamed(SAVING, lambda k: t.backed(b.conversation_id, since, k)).blocked


def test_only_spawn_agent_backs_starting_a_seat(tmp_path):
    t, b, since, out = _ran(tmp_path, "research", {"query": "Acme Mexico MLS"})
    assert out.get("ok") is True, out
    assert t.backed(b.conversation_id, since, ("action", "start")) is True        # "I've started the research"
    assert t.backed(b.conversation_id, since, ("action", "start", "seat")) is False
    assert _streamed(STARTING, lambda k: t.backed(b.conversation_id, since, k)).blocked


def test_a_refused_tool_says_it_did_not_run_and_logs_it(tmp_path, caplog):
    t, _ = _tools(tmp_path)
    b = _fleet(t)
    t.fence(b.conversation_id)
    with caplog.at_level(logging.INFO, logger="arturo-native"):
        out = t.execute(b, "c9", "spawn_agent", json.dumps({"session_name": "research-acme", "task": "intent topics"}))
    assert out["ok"] is False and out["error"] == "FENCED"
    assert "did NOT run" in out["detail"] and "never say it is starting" in out["detail"]
    assert "TOOL-REFUSED spawn_agent c9 FENCED" in caplog.text


def test_late_note_chunks_fit_the_append_cap():
    from services.arturo.native import protocol, server as srv
    notes = srv.NativeCall._late_notes("list_agents", True, "agent-orchestra-builder-g136 " * 400)
    assert len(notes) > 1 and all(len(n) <= protocol.APPEND_MAX_TOKENS * 3 for n in notes)


# ---- the same call hit the $0.50 cost cap mid-sentence: the caller's last turn never reached the transcript ----------
def test_a_cap_close_waits_for_the_callers_last_words():
    from services.arturo.native.server import cap_grace
    cap = "call cost cap ($0.50)"
    assert cap_grace(cap, 100.0, None, voiced_end=99.5, heard_last=None, grace_s=10) == (True, 100.0)   # speaking
    assert cap_grace(cap, 103.0, 100.0, voiced_end=99.5, heard_last=102.0, grace_s=10) == (True, 100.0)  # transcribing
    assert cap_grace(cap, 105.0, 100.0, voiced_end=99.5, heard_last=102.0, grace_s=10) == (False, 100.0)  # quiet 2 s
    assert cap_grace(cap, 110.5, 100.0, voiced_end=110.4, heard_last=110.4, grace_s=10) == (False, 100.0)  # never past
    assert cap_grace("you hung up", 100.0, None, voiced_end=99.9, heard_last=99.9, grace_s=10) == (False, None)
    assert cap_grace("idle for 90 s", 100.0, None, voiced_end=99.9, heard_last=None, grace_s=10)[0] is False
