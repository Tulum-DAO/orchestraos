"""A seat start refused READ_BACK_FIRST runs once Arturo has read it back (call native-555b6f6a0225, 2027-01-02).

The caller asked in full for gym research; research was refused READ_BACK_FIRST, Arturo read it back ("I'll start a
seat called bjj-ad-scan to map gyms ...") and said "while that gets going", and nothing ever called research again: the
refusal asked the backend to call again, but its turn ended with the read-back sentence. The server now keeps the
refused call and runs it itself when Arturo's finished utterance reads it back, once, unless the caller spoke first.
"""
import json
import time

from services.arturo.native import server as srv
from services.arturo.native.tests.test_native import FakeExecutor, _fence, _fleet, _server, _tools  # noqa: F401

ASK = {"query": "map every martial arts gym within fifty miles of the zip code and find their active ads"}
READ_BACK = "I'll start a seat called gym-ad-scan to map every martial arts gym within fifty miles and find active ads."


class _Spoken:
    def __init__(self, text=""):
        self.text = text

    def __call__(self, conversation_id):
        return self.text


def _held_tools(tmp_path):
    t, ex = _tools(tmp_path)
    said = _Spoken("Sure.")
    t.spoken_fn = said
    b = _fleet(t)
    out = t.execute(b, "r1", "research", json.dumps(ASK))
    assert out["error"] == "READ_BACK_FIRST" and ex.calls == []
    return t, ex, b, said


def test_the_refusal_names_the_tool_it_refused(tmp_path):
    t, ex = _tools(tmp_path, spoken="Sure.")
    out = t.execute(_fleet(t), "r1", "research", json.dumps(ASK))
    assert "research" in out["detail"] and "spawn_agent" not in out["detail"]


def test_a_read_back_hands_the_refused_call_back_once(tmp_path):
    t, ex, b, said = _held_tools(tmp_path)
    said.text = READ_BACK
    held = t.take_read_back(b.conversation_id)
    assert held is not None
    binding, call_id, name, arguments_json = held
    assert name == "research" and json.loads(arguments_json) == ASK and call_id != "r1"
    assert t.take_read_back(b.conversation_id) is None                  # once
    out = t.execute(binding, call_id, name, arguments_json)
    assert out["ok"] and ex.calls == [("research", ASK, "fleet")]


def test_words_that_do_not_read_it_back_run_nothing(tmp_path):
    t, ex, b, said = _held_tools(tmp_path)
    said.text = "Okay, got it."
    assert t.take_read_back(b.conversation_id) is None
    said.text = READ_BACK                                                # still held until the caller speaks
    assert t.take_read_back(b.conversation_id) is not None


def test_the_caller_speaking_first_drops_the_held_call(tmp_path):
    # "no, wait": a new caller turn before the read-back was finished means the start waits for a fresh ask
    t, ex, b, said = _held_tools(tmp_path)
    t.new_turn(b.conversation_id)
    said.text = READ_BACK
    assert t.take_read_back(b.conversation_id) is None


def test_a_held_call_goes_stale(tmp_path):
    t, ex, b, said = _held_tools(tmp_path)
    t.clock = lambda: time.time() + 10 * 60
    said.text = READ_BACK
    assert t.take_read_back(b.conversation_id) is None


def test_when_the_model_calls_again_itself_the_server_does_not_run_a_second_one(tmp_path):
    t, ex, b, said = _held_tools(tmp_path)
    said.text = READ_BACK
    assert t.execute(b, "r2", "research", json.dumps(ASK))["ok"]
    assert t.take_read_back(b.conversation_id) is None
    assert len(ex.calls) == 1


def test_once_the_server_took_it_the_models_own_second_call_is_refused_in_that_turn(tmp_path):
    t, ex, b, said = _held_tools(tmp_path)
    said.text = READ_BACK
    binding, call_id, name, arguments_json = t.take_read_back(b.conversation_id)
    out = t.execute(b, "r2", "research", json.dumps(ASK))
    assert out["error"] == "ALREADY_STARTING"
    assert t.execute(binding, call_id, name, arguments_json)["ok"]
    assert len(ex.calls) == 1
    t.new_turn(b.conversation_id)                                        # a fresh ask in the next turn is not blocked
    assert t.execute(b, "r3", "research", json.dumps(ASK))["ok"]


def test_the_end_of_arturos_read_back_utterance_runs_the_call_and_its_result_comes_in(tmp_path, monkeypatch):
    call = srv.NativeCall(_server(tmp_path, monkeypatch), None, "fleet", "iphone")
    ex = call.server.tools.executor
    conv = call.binding.conversation_id
    tools = call.session.orchestra.tools
    call.server.calls[conv] = call
    call.session.spoken_turn = "Sure."
    assert tools.execute(call.binding, "r1", "research", json.dumps(ASK))["error"] == "READ_BACK_FIRST"
    queued = []
    monkeypatch.setattr(call, "_late", lambda cid, name, ok, text: queued.append((cid, name, ok, text)))
    call.session.spoken_turn = READ_BACK
    call._end_utterance(time.monotonic())
    end = time.monotonic() + 3
    while not queued and time.monotonic() < end:
        time.sleep(0.02)
    assert [c[0] for c in ex.calls] == ["research"]
    assert len(queued) == 1 and queued[0][1] == "research" and queued[0][2] is True
    assert "Task queued" in queued[0][3]


def test_an_utterance_that_is_not_the_read_back_runs_nothing(tmp_path, monkeypatch):
    call = srv.NativeCall(_server(tmp_path, monkeypatch), None, "fleet", "iphone")
    ex = call.server.tools.executor
    conv = call.binding.conversation_id
    call.server.calls[conv] = call
    call.session.spoken_turn = "Sure."
    assert call.session.orchestra.tools.execute(call.binding, "r1", "research", json.dumps(ASK))["error"] \
        == "READ_BACK_FIRST"
    call._end_utterance(time.monotonic())
    time.sleep(0.2)
    assert ex.calls == []


def test_a_spoken_read_back_of_a_held_start_backs_a_progress_claim(tmp_path, monkeypatch):
    # the server runs the held start when this utterance ends, so "that's running now" after the read-back is true and
    # is not cut off (a cut would owe "I haven't actually done that yet" just before the start runs)
    from services.arturo.native import claim_gate
    progress = claim_gate.claim_kind("That's running now.")
    call = srv.NativeCall(_server(tmp_path, monkeypatch), None, "fleet", "iphone")
    conv = call.binding.conversation_id
    call.server.calls[conv] = call
    tools = call.session.orchestra.tools
    call.session.spoken_turn = "Sure."
    assert tools.execute(call.binding, "r1", "research", json.dumps(ASK))["error"] == "READ_BACK_FIRST"
    assert not call.gate.is_backed(progress)                           # nothing read back yet
    call.session.spoken_turn = READ_BACK
    assert call.gate.is_backed(progress)
    tools.new_turn(conv)                                                # the caller spoke: the hold is gone
    assert not call.gate.is_backed(progress)
