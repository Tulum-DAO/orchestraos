"""RED-first: one ask on a call sends one message, however many requests carry it (call vc_f980737b1b77fbfa shape).

The sequence below is that call's, reworded: an ask sent to a project seat, the same utterance re-sent by the
vendor 40 s later (the brain rewords the subject), then a partial utterance that sent two messages followed by its
full version, repeated. Only the first of each pair may reach the seat; a new ask still goes."""
from services.arturo import send_ledger as sl

ASK_1 = ("Well, we already have a way to collect on deals like that. I gave him access to the payment account since "
         "then, so he should be able to do it himself")
ASK_2_PARTIAL = "The reason I'm saying that is because you keep responding with the phrase on it"
ASK_2_FULL = ASK_2_PARTIAL + ", but that phrase doesn't appear in your transcript. I just see something canned."
ASK_3 = "Also ask the project seat for the partner price list."
CALL = "conv_synthetic_0001"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _msg(to, subject):
    return {"from_agent": "arturo", "to_agent": to, "subject": subject, "body": "..."}


def test_the_calls_sequence_sends_each_ask_once():
    clock = Clock()
    led = sl.CallSendLedger(now=clock)
    sent = []

    def send(tool, args, said):
        prior = led.prior(CALL, tool, args, said)
        if prior is not None:
            return prior
        receipt = f"Message sent to {args.get('to_agent', tool)}: [msg_{len(sent) + 1:04d}]"
        sent.append((tool, args.get("to_agent")))
        led.record(CALL, tool, args, said, receipt)
        return receipt

    first = send("agent_message", _msg("pm-project", "Spec request: admin portal"), ASK_1)
    clock.t += 40
    again = send("agent_message", _msg("pm-project", "Spec: admin portal to charge partners"), ASK_1)
    assert again == first
    clock.t += 30
    send("agent_message", _msg("gm", "Voice pipeline: canned replies"), ASK_2_PARTIAL)
    send("agent_message", _msg("dev-seat", "Bug report: canned replies"), ASK_2_PARTIAL)
    for _ in range(3):
        clock.t += 12
        send("agent_message", _msg("gm", "Arturo voice: canned 'on it' replies, missing transcript"), ASK_2_FULL)
        send("agent_message", _msg("dev-seat", "Bug: no live transcript, canned phrase"), ASK_2_FULL)
    send("agent_message", _msg("pm-project", "Partner price list"), ASK_3)
    assert sent == [("agent_message", "pm-project"), ("agent_message", "gm"), ("agent_message", "dev-seat"),
                    ("agent_message", "pm-project")]


def test_a_full_utterance_sent_first_also_covers_its_shorter_resend():
    led = sl.CallSendLedger(now=Clock())
    led.record(CALL, "gm_command", {"prompt": "x"}, ASK_2_FULL, "gm has it")
    assert led.prior(CALL, "gm_command", {"prompt": "y"}, ASK_2_PARTIAL) == "gm has it"


def test_a_refused_send_never_blocks_the_retry():
    led = sl.CallSendLedger(now=Clock())
    args = _msg("pm-project", "s")
    assert led.record(CALL, "agent_message", args, ASK_1, "NOT RUN: I'm not sure which agent 'x' means") is False
    assert led.prior(CALL, "agent_message", args, ASK_1) is None


def test_after_the_window_the_same_ask_goes_again():
    clock = Clock()
    led = sl.CallSendLedger(now=clock)
    led.record(CALL, "agent_message", _msg("gm", "s"), ASK_1, "Message sent to gm: [msg_1]")
    clock.t += sl.TTL_S + 1
    assert led.prior(CALL, "agent_message", _msg("gm", "s"), ASK_1) is None


def test_another_call_or_recipient_or_tool_is_not_covered():
    led = sl.CallSendLedger(now=Clock())
    led.record(CALL, "agent_message", _msg("gm", "s"), ASK_1, "Message sent to gm: [msg_1]")
    assert led.prior("conv_other", "agent_message", _msg("gm", "s"), ASK_1) is None
    assert led.prior(CALL, "agent_message", _msg("pm-project", "s"), ASK_1) is None
    assert led.prior(CALL, "send_telegram", {"message": "s"}, ASK_1) is None


def test_only_a_send_that_went_out_is_recorded():
    led = sl.CallSendLedger(now=Clock())
    args = _msg("pm-project", "")
    for failed in ("to_agent and subject are required.", "Failed to send message: db locked",
                   "Blocked: message looks like an internal context summary", ""):
        assert led.record(CALL, "agent_message", args, ASK_1, failed) is False, failed
    assert led.record(CALL, "send_telegram", {"message": "x"}, ASK_1,
                      "Message already handled (dup) — not resent (anti-spam guard).") is False
    assert led.record(CALL, "gm_command", {"prompt": "x"}, ASK_1,
                      "Could not reach gm just now (the message store refused it).") is False
    assert led.record(CALL, "inject_message", {"session_name": "seat", "message": "x"}, ASK_1,
                      "'seat' is mid-turn: the message is queued and reaches it when this turn ends.") is True
    assert led.record(CALL, "gm_command", {"prompt": "x"}, ASK_2_FULL, "gm has it; the answer comes to your chat.")
    # gm's own dedupe answer is not a send: recording it would restart this ledger's window on a stale send
    assert led.record(CALL, "gm_command", {"prompt": "x"}, ASK_3,
                      "That question already went to gm (msg_1); gm has it; the answer comes to your chat.") is False


def test_recipient_ids_that_differ_only_in_punctuation_are_different_recipients():
    led = sl.CallSendLedger(now=Clock())
    led.record(CALL, "agent_message", _msg("dev-seat", "s"), ASK_1, "Message sent to dev-seat: [msg_1]")
    assert led.prior(CALL, "agent_message", _msg("dev--seat", "s"), ASK_1) is None
    assert led.prior(CALL, "agent_message", _msg("dev_seat", "s"), ASK_1) is None
    assert led.prior(CALL, "agent_message", _msg("Dev-Seat ", "s"), ASK_1) is not None


def test_a_short_utterance_never_matches_by_prefix():
    assert sl.same_ask("yes", "yes") is True
    assert sl.same_ask("yes", "yes, and also tell the other seat") is False


def test_non_send_tools_and_missing_call_ids_are_ignored():
    led = sl.CallSendLedger(now=Clock())
    assert led.record(CALL, "query_knowledge", {"q": "x"}, ASK_1, "ok") is False
    assert led.record("", "agent_message", _msg("gm", "s"), ASK_1, "Message sent") is False
    assert led.prior(None, "agent_message", _msg("gm", "s"), ASK_1) is None


# ---- the seam: the voice tool loop consults the call's ledger across requests -----------------------------------
import json  # noqa: E402
import types  # noqa: E402

from services.arturo.brain import make_response, _tool_call  # noqa: E402
from services.arturo.test_text_turn_brain import P  # noqa: F401,E402 — the shared fixture


def _voice_request(P, conv_id, said):
    with P.app.test_client() as c:
        r = c.post("/v1/chat/completions",
                   json={"messages": [{"role": "user", "content": said}], "stream": True,
                         "system__conversation_id": conv_id},
                   headers={"X-Arturo-Internal": P._INTERNAL_NONCE})
        return P._sse_text(r.get_data(as_text=True))


def _brain_sends(P, subjects):
    n = {"i": 0}

    def complete(model=None, messages=None, **kw):
        if messages and messages[-1].get("role") == "tool":
            return make_response("Sent.", None, "stop")
        n["i"] += 1
        return make_response(None, [_tool_call("agent_message", _msg("pm-project", subjects[(n["i"] - 1) % len(subjects)]))])

    P.brain = types.SimpleNamespace(kind="test", model="default", complete=complete,
                                    describe=lambda: {"kind": "test", "model": "default"})


def _count_sends(P, monkeypatch):
    sent = []

    def run(name, args, user_turns=None):
        sent.append((name, args.get("subject")))
        return f"Message sent to {args.get('to_agent')}: [msg_{len(sent):04d}] {args.get('subject')}"
    monkeypatch.setattr(P, "execute_tool", run)
    return sent


def test_a_resent_utterance_on_the_same_call_does_not_send_again(P, monkeypatch):
    monkeypatch.setattr(P, "_SEND_LEDGER", sl.CallSendLedger(), raising=False)
    _brain_sends(P, ["Spec request: admin portal", "Spec: admin portal to charge partners"])
    sent = _count_sends(P, monkeypatch)
    monkeypatch.setattr(P._REQ_GUARD, "is_duplicate", lambda *a, **k: False)   # F2 (15 s identical) off: the 40 s re-send
    _voice_request(P, "conv_seam_1", ASK_1)
    _voice_request(P, "conv_seam_1", ASK_1)
    assert sent == [("agent_message", "Spec request: admin portal")], sent


def test_a_new_ask_or_another_call_still_sends(P, monkeypatch):
    monkeypatch.setattr(P, "_SEND_LEDGER", sl.CallSendLedger(), raising=False)
    _brain_sends(P, ["one", "two", "three"])
    sent = _count_sends(P, monkeypatch)
    monkeypatch.setattr(P._REQ_GUARD, "is_duplicate", lambda *a, **k: False)   # F2 (15 s identical) off: the 40 s re-send
    _voice_request(P, "conv_seam_2", ASK_1)
    _voice_request(P, "conv_seam_2", ASK_3)
    _voice_request(P, "conv_seam_3", ASK_1)
    assert len(sent) == 3, sent
