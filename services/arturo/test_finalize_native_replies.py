"""RED-first (a real native call, 2027-01-02): Arturo answered the caller's last ask, but the phone posted its
journal before it committed that reply's row, so the journal ended on the ask and the tool: the miss ledger said "no
answer", and the summary paired the ask with the reply before it. Finalize now folds in what the native server says
Arturo said (its ledger's `spoken` rows) wherever the phone's journal has no row for it, and never twice."""
import importlib.util
import json
import pathlib
import time

from services.arturo import finalize_merge as fm
from services.arturo.native.tool_ledger import ToolLedger

ANSWER = "It's the card about the corrected Monday invite."


def test_a_reply_the_phone_never_committed_is_folded_in_once():
    client = [{"role": "user", "text": "What about now", "ts": 10.0},
              {"role": "arturo", "text": "Now you're on the Approvals page.", "ts": 13.0},
              {"role": "user", "text": "What approval am I looking at?", "ts": 14.0},
              {"role": "tool", "tool": "read_screen_context", "ts": 14.1}]
    spoken = [{"role": "arturo", "text": "Now you're on the Approvals page.", "ts": 11.5, "source": "native", "said_seq": 0},
              {"role": "arturo", "text": ANSWER, "ts": 31.4, "source": "native", "said_seq": 1}]
    out = fm.fold_native_replies(client, spoken)
    assert [t.get("text") for t in out if t["role"] == "arturo"] == ["Now you're on the Approvals page.", ANSWER]
    assert out[-1] == {"role": "arturo", "text": ANSWER, "ts": 31.4, "source": "native", "said_seq": 1}
    spelled = [dict(t, text=t["text"].replace("invite", "invitation")) if t.get("source") == "native" else t for t in out]
    assert fm.fold_native_replies(spelled, spoken) == spelled               # re-notify after a spelling fix: still once
    assert fm.fold_native_replies(out, spoken) == out                       # a re-notify folds nothing again


def test_a_client_row_is_never_overwritten():
    # the phone committed the start of the reply when the call stopped: that row stays as it is, and no second row
    client = [{"role": "user", "text": "What approval am I looking at?", "ts": 14.0},
              {"role": "arturo", "text": "It's the card", "ts": 15.0}]
    assert fm.fold_native_replies(client, [{"role": "arturo", "text": ANSWER, "ts": 31.4, "source": "native"}]) == client


def test_a_short_earlier_reply_does_not_hide_a_later_missing_one():
    client = [{"role": "user", "text": "Is it pending?", "ts": 1.0},
              {"role": "arturo", "text": "Yes.", "ts": 2.0},
              {"role": "user", "text": "Which one?", "ts": 3.0}]
    later = {"role": "arturo", "text": "Yes, the card about the invite.", "ts": 9.0, "source": "native"}
    out = fm.fold_native_replies(client, [{"role": "arturo", "text": "Yes.", "ts": 2.1, "source": "native"}, later])
    assert out == client + [later]


def test_spelling_and_punctuation_differences_are_the_same_row():
    client = [{"role": "arturo", "text": "Hey Ada, how's it going?", "ts": 5.0}]
    assert fm.fold_native_replies(client, [{"role": "arturo", "text": "Hey ada how's it going", "ts": 4.0}]) == client


def test_the_ledger_rows_read_back_as_arturo_turns(tmp_path):
    led = ToolLedger(tmp_path / "native")
    led.record_spoken("native-x", [{"text": "One.", "ts": 1.0}, {"text": ANSWER, "ts": 2.0}])
    path = tmp_path / "native" / "tool_ledger.sqlite3"
    assert fm.native_spoken_turns("native-x", path) == [
        {"role": "arturo", "text": "One.", "ts": 1.0, "source": "native", "said_seq": 0},
        {"role": "arturo", "text": ANSWER, "ts": 2.0, "source": "native", "said_seq": 1}]
    assert fm.native_spoken_turns("conv_el", path) == []                       # not a native call
    assert fm.native_spoken_turns("native-x", tmp_path / "missing.sqlite3") == []


def test_finalize_folds_the_lost_reply_into_the_journal_and_the_summary(monkeypatch, tmp_path):
    calls = tmp_path / "calls"
    calls.mkdir()
    monkeypatch.setenv("ARTURO_VOICE_CALLS_DIR", str(calls))
    spec = importlib.util.spec_from_file_location("arturo_proxy_native_replies",
                                                  pathlib.Path("services/arturo/arturo-proxy.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m._GM_INJECT_ENABLED = False
    led = ToolLedger(tmp_path / "native")
    led.run_once_external("c1", "native-r1", "fleet", "read_screen_context", {},
                          lambda: ({"ok": True, "result": "approval apr_1"}, None))
    now = time.time() + 27                    # the tool ran at now - 27: after the ask, before the answer
    led.record_spoken("native-r1", [{"text": "Now you're on the Approvals page.", "ts": now - 30},
                                    {"text": ANSWER, "ts": now - 2}])
    monkeypatch.setattr(m, "NATIVE_TOOL_LEDGER", tmp_path / "native" / "tool_ledger.sqlite3")
    (calls / "vc_client_nr1.json").write_text(json.dumps({
        "call_id": "vc_client_nr1", "source": "client", "status": "ended", "conv_id": "native-r1",
        "started_at": now - 60, "ended_at": now,
        "turns": [{"role": "user", "text": "What about now", "ts": now - 33},
                  {"role": "arturo", "text": "Now you're on the Approvals page.", "ts": now - 28},
                  {"role": "user", "text": "What approval am I looking at?", "ts": now - 26}]}))
    assert m.finalize_from_client(client_call_id="vc_client_nr1", conv_id="native-r1") is True
    j = json.loads((calls / "vc_client_nr1.json").read_text())
    roles = [t["role"] for t in j["turns"] if t["role"] != "surface"]
    assert roles[-1] == "arturo" and j["turns"][-1]["text"] == ANSWER, j["turns"]
    assert roles.count("arturo") == 2
    assert j["summary"].endswith(ANSWER)
    # the thread's own lines are only what the phone committed: the server's record reaches the journal and gm only
    assert all(t.get("source") != "native" or t.get("role") == "tool" for t in j.get("own_turns", []))
