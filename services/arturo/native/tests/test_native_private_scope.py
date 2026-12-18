"""A private app's NATIVE calls (private_scope.py through tools.ArturoTools, server.NativeCall and session): a call is
private from its first private-app context frame (context feed on or off) or its first progress_ tool; from then on
only that app's tools run, the other processes are told by the id-only marker, and the call leaves no words in its
claims, its report, the miss ledger, or an after-call line."""
import json
import threading
import types

import pytest

from services.arturo import private_scope as ps
from services.arturo.native import server as srv
from services.arturo.native.session import NativeSession
from services.arturo.native.tool_ledger import ToolLedger
from services.arturo.native.tools import ArturoTools

FAKE = "the lighthouse keeper in Oaxaca owes me nine blue kites"


class Fake:
    non_fleet = frozenset()

    def __init__(self):
        self.calls = []

    def specs(self, fleet):
        return {"progress_get_today": ("Today in the private app", {"type": "object", "properties": {}}),
                "list_agents": ("List agents", {"type": "object", "properties": {}}),
                "gm_command": ("Ask gm", {"type": "object", "properties": {"command": {"type": "string"}}})}

    def __call__(self, name, args, principal, fenced=False, user_turns=None, call=None):
        self.calls.append((name, args))
        return "ok"


@pytest.fixture()
def marker(tmp_path, monkeypatch):
    p = tmp_path / "private-calls.json"
    monkeypatch.setenv(ps.MARKER_ENV, str(p))
    return p


def _tools(tmp_path):
    return ArturoTools(ToolLedger(tmp_path / "led"), executor=Fake())


def test_a_progress_tool_makes_the_call_private_and_then_only_its_tools_run(tmp_path, marker):
    t = _tools(tmp_path)
    b = t.bind("fleet", "iphone", "conv-n1")
    assert t.execute(b, "c1", "list_agents", "{}")["ok"]                                  # ordinary before
    t.new_turn("conv-n1")                                                                # the caller spoke again
    assert t.execute(b, "c2", "progress_get_today", "{}")["ok"]
    t.new_turn("conv-n1")
    assert t.is_private("conv-n1") and ps.call_marked([ps.journal_id("conv-n1")])
    out = t.execute(b, "c3", "gm_command", json.dumps({"command": FAKE}))
    assert out["error"] == "PRIVATE_APP" and ("gm_command", {"command": FAKE}) not in t.executor.calls
    other = t.bind("fleet", "iphone", "conv-n2")
    assert t.execute(other, "c4", "list_agents", "{}")["ok"]                              # another call is untouched


def _call(tmp_path, tools):
    c = srv.NativeCall.__new__(srv.NativeCall)
    c.server = types.SimpleNamespace(tools=tools)
    c.binding = types.SimpleNamespace(conversation_id="conv-n3")
    c.mode = "live"
    c._late_lock = threading.Lock()
    c._ended = False
    c._host = c._host_pending = None
    c._host_sends = 0
    c._snapshot = None
    return c


@pytest.mark.parametrize("feed_on", [True, False])
def test_a_context_frame_from_inside_progress_makes_the_call_private_feed_or_not(tmp_path, marker, monkeypatch,
                                                                                  feed_on):
    monkeypatch.setattr(srv, "CONTEXT_ENABLED", feed_on)
    t = _tools(tmp_path)
    c = _call(tmp_path, t)
    c._on_context({"type": "context", "app": "progress", "host": {"route": "/progress/checkin"}})
    assert t.is_private("conv-n3") and ps.call_marked([ps.journal_id("conv-n3")])


def test_a_private_call_posts_nothing_after_the_hang_up(tmp_path, marker, monkeypatch):
    t = _tools(tmp_path)
    c = _call(tmp_path, t)
    t.mark_private("conv-n3", "app")
    c._post_after_call = lambda **k: (_ for _ in ()).throw(AssertionError("nothing is posted for a private call"))
    c._end_late(0.0)
    assert c._ended is True


def test_a_private_calls_claims_keep_no_words(tmp_path, marker):
    t = _tools(tmp_path)
    t.mark_private("conv-n4", "tool")
    s = NativeSession.__new__(NativeSession)
    s.binding = types.SimpleNamespace(conversation_id="conv-n4")
    s.tool_outputs = {"x": {"task_id": "task-1"}}
    s.claims, s.turn_text = [], f"I saved {FAKE}"
    s.orchestra = types.SimpleNamespace(tools=t, ledger=t.ledger)
    s._record_claim()
    assert s.claims == [("", "task-1")]
    blob = b"".join(p.read_bytes() for p in (tmp_path / "led").rglob("*") if p.is_file())
    assert FAKE.encode() not in blob


def test_a_private_calls_report_is_written_without_words(tmp_path):
    rep = {"conversation_id": "conv-n5", "claims": [[f"I saved {FAKE}", None]], "billed_s": 3.0,
           "dropped_requests": [{"heard": FAKE, "said": "ok then"}]}
    out = ps.strip_words(rep)
    assert FAKE not in json.dumps(out) and out["billed_s"] == 3.0


def test_a_private_tool_never_runs_in_a_turn_where_other_tools_already_ran(tmp_path, marker):
    t = _tools(tmp_path)
    b = t.bind("fleet", "iphone", "conv-n6")
    assert t.execute(b, "c1", "list_agents", "{}")["ok"]
    t._fenced.discard("conv-n6")                                    # (a lookup fence aside)
    assert t.execute(b, "c2", "progress_get_today", "{}")["error"] == "OWN_TURN" and not t.is_private("conv-n6")
    t.new_turn("conv-n6")
    assert t.execute(b, "c3", "progress_get_today", "{}")["ok"] and t.is_private("conv-n6")


def test_a_private_tools_ledger_row_keeps_arg_keys_and_the_outcome_only(tmp_path, marker):
    t = _tools(tmp_path)
    class Worded(Fake):
        def __call__(self, name, args, principal, **k):
            return f"Logged: {FAKE}"
    t.executor = Worded()
    b = t.bind("fleet", "iphone", "conv-n7")
    out = t.execute(b, "c1", "progress_get_today", json.dumps({"note": FAKE, "mood": "anxious"}))
    assert out["ok"] and FAKE in out["result"]                       # the model still hears the result in the call
    rows = t.ledger.calls_for("conv-n7", 12)
    assert rows and all(FAKE not in r["args_json"] + r["result_json"] for r in rows)
    assert all("anxious" not in r["args_json"] for r in rows)
    assert json.loads(rows[0]["args_json"]) == {"arg_keys": ["mood", "note"]}
    blob = b"".join(p.read_bytes() for p in (tmp_path / "led").rglob("*") if p.is_file())
    assert FAKE.encode() not in blob and b"anxious" not in blob
    out2 = t.execute(b, "c1", "progress_get_today", json.dumps({"note": FAKE}))       # a repeated id: the stub
    assert FAKE not in json.dumps(out2)


def test_a_private_tool_is_never_handed_over(tmp_path):
    runner = srv.ToolRunner.__new__(srv.ToolRunner)
    runner.tools = types.SimpleNamespace(app_of=lambda name: None)          # the app group switched off
    assert runner.holds("progress_get_today") and not runner.holds("list_agents")


class _Delivery:
    def __init__(self):
        self.rows = []

    def queue(self, task_id, conv, note):
        self.rows.append(note)


@pytest.mark.parametrize("ended", [False, True])
def test_a_late_result_in_a_private_call_keeps_no_words_and_posts_nothing(tmp_path, marker, ended):
    t = _tools(tmp_path)
    c = _call(tmp_path, t)
    t.mark_private("conv-n3", "app")
    c._late_raw = {}
    c._ended = ended
    c.session = types.SimpleNamespace(delivery=_Delivery())
    c._post_after_call = lambda **k: (_ for _ in ()).throw(AssertionError("nothing is posted for a private call"))
    assert c._late("t1", "list_agents", True, f"Result: {FAKE}")
    assert c.session.delivery.rows and all(FAKE not in n for n in c.session.delivery.rows)
    assert all(FAKE not in json.dumps(v) for v in c._late_raw.values())


def test_an_after_call_answer_that_turned_private_is_never_posted(monkeypatch):
    mod = types.SimpleNamespace(text_turn=lambda *a, **k: (200, {"reply_text": FAKE, "private": True}))
    monkeypatch.setitem(srv._PROXY, "mod", mod)
    assert srv._text_arturo_answer("what did I log today?", "web_t1", "fleet") == ""
    mod.text_turn = lambda *a, **k: (200, {"reply_text": "Two agents are running."})
    assert srv._text_arturo_answer("who is running?", "web_t1", "fleet") == "Two agents are running."


def test_a_call_that_turns_private_redacts_the_tools_it_ran_before(tmp_path, marker):
    class Worded(Fake):
        def __call__(self, name, args, principal, **k):
            return f"Sent: {FAKE}"
    t = _tools(tmp_path)
    t.executor = Worded()
    b = t.bind("fleet", "iphone", "conv-n8")
    assert t.execute(b, "c1", "list_agents", json.dumps({"filter": FAKE}))["ok"]
    assert FAKE in t.ledger.calls_for("conv-n8", 12)[0]["args_json"]          # the control: an ordinary call
    t.mark_private("conv-n8", "app")
    rows = t.ledger.calls_for("conv-n8", 12)
    assert json.loads(rows[0]["args_json"]) == {"arg_keys": ["filter"]}
    blob = b"".join(p.read_bytes() for p in (tmp_path / "led").rglob("*") if p.is_file())
    assert FAKE.encode() not in blob
