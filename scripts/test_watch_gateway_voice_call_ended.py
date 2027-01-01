"""POST /voice-call-ended keeps the Arturo thread a call names (item 10).

The dashboard's native engine sends `thread_id` (the thread the call was started from); the gateway stores it on the
client journal so the proxy's finalize can write the call's card there. Optional: a malformed one is ignored, never a
400 (iOS/watch post here too and send none). Scratch VOICE_CALLS_DIR; the :5071 finalize hop is a stand-in.
"""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import watch_gateway as G  # noqa: E402


class _Req:
    def __init__(self, payload):
        self.headers = {"Authorization": "Bearer secret_tok"}
        self._payload = payload
        self.query = {}
        self.match_info = {}

    async def json(self):
        return self._payload


@pytest.fixture
def gw(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "gateway_token", lambda: "secret_tok")
    monkeypatch.setattr(G, "_authorized", lambda request: True)
    monkeypatch.setattr(G, "VOICE_CALLS_DIR", tmp_path)
    hops = []

    async def notify(conv_id, call_id):
        hops.append((conv_id, call_id))
        return True
    monkeypatch.setattr(G, "_notify_arturo_finalize", notify)
    # who posted: stubbed (the real one resolves the device store and may write the stamp secret)
    monkeypatch.setattr(G, "_arturo_principal_headers", lambda request, voice=True: {"X-Arturo-Principal": "fleet"})
    return tmp_path, hops


def _post(body):
    r = asyncio.run(G.handle_voice_call_ended(_Req(body)))
    return r.status, json.loads(r.body)


def _body(**extra):
    return {"started_at": 1_800_000_000.0, "ended_at": 1_800_000_030.0, "conv_id": "native-abc",
            "turns": [{"role": "user", "text": "hi", "ts": 1_800_000_001.0}], **extra}


def test_a_valid_thread_id_is_stored_on_the_journal(gw):
    d, hops = gw
    status, out = _post(_body(thread_id="web_k3j9x2ab"))
    assert status == 200 and out["ok"]
    j = json.loads((d / f"{out['call_id']}.json").read_text())
    assert j["thread_id"] == "web_k3j9x2ab"
    assert hops == [("native-abc", out["call_id"])]


@pytest.mark.parametrize("bad", ["", "has space", "a/b", "x" * 81, "web_1\n", 42, ["web_1"], {"id": 1}, None])
def test_a_malformed_thread_id_is_ignored_never_a_400(gw, bad):
    d, _ = gw
    status, out = _post(_body(thread_id=bad))
    assert status == 200 and out["ok"]
    j = json.loads((d / f"{out['call_id']}.json").read_text())
    assert "thread_id" not in j


def test_no_thread_id_journal_is_unchanged(gw):
    d, _ = gw
    status, out = _post(_body())
    j = json.loads((d / f"{out['call_id']}.json").read_text())
    # received_at: the server's receive time, kept for the voice-latency report (additive)
    assert set(j) == {"call_id", "started_at", "ended_at", "page", "status", "source", "turns", "summary", "conv_id",
                      "received_at"}


def test_the_journal_names_who_posted_the_thread_for_the_card(gw, monkeypatch):
    d, _ = gw
    status, out = _post(_body(thread_id="web_k3j9x2ab"))
    assert json.loads((d / f"{out['call_id']}.json").read_text())["thread_principal"] == "fleet"
    monkeypatch.setattr(G, "_arturo_principal_headers", lambda request, voice=True: {"X-Arturo-Principal": "device:d1"})
    status, out = _post(_body(thread_id="web_k3j9x2ab", conv_id="native-dev"))
    assert json.loads((d / f"{out['call_id']}.json").read_text())["thread_principal"] == "device:d1"


def test_the_phones_playback_stamps_and_the_receive_time_are_kept(gw):
    """Voice latency leg 2: the phone posts when it was tapped and when audio first played; the journal keeps them,
    plus the server's received_at, so the phone's clock offset can be worked out."""
    d, _ = gw
    pb = {"tap_at": 1764540000.1, "greeting_played_at": 1764540005.9, "first_audio_at": [1764540005.9, 1764540011.2],
          "posted_at": 1764540100.0, "engine": "gptlive"}
    status, out = _post(_body(playback=pb))
    assert status == 200 and out["ok"]
    j = json.loads((d / f"{out['call_id']}.json").read_text())
    assert j["playback"] == pb
    assert isinstance(j["received_at"], float) and j["received_at"] > 1.7e9


@pytest.mark.parametrize("bad", ["x", 5, ["tap_at"], {"tap_at": "soon", "engine": 7, "first_audio_at": ["a", 1.0],
                                                      "extra": {"nested": 1}, "note": "x" * 500}])
def test_anything_else_in_playback_is_dropped_never_a_400(gw, bad):
    d, _ = gw
    status, out = _post(_body(playback=bad))
    assert status == 200 and out["ok"]
    j = json.loads((d / f"{out['call_id']}.json").read_text())
    pb = j.get("playback", {})
    assert all(isinstance(v, (int, float)) or (isinstance(v, list) and all(isinstance(x, (int, float)) for x in v))
               or (k == "engine" and isinstance(v, str) and len(v) <= 40) for k, v in pb.items())
    assert "tap_at" not in pb and "extra" not in pb and "note" not in pb


# ---- a private call (services/arturo/private_scope.py) leaves no words here ----------------------------------------
# The marker tests need services/arturo/private_scope.py (#956); on a tree without it they skip, and the page's own
# flag and the ordinary paths still run.
import hashlib  # noqa: E402


@pytest.fixture
def PS():
    return pytest.importorskip("services.arturo.private_scope")


def _journal(d, out):
    return json.loads((d / f"{out['call_id']}.json").read_text())


def _jid(conv):
    return "vc_client_" + hashlib.sha1(conv.encode()).hexdigest()[:12]


def test_a_call_the_page_calls_private_keeps_no_turn(gw):
    d, hops = gw
    side = d / f"{_jid('native-abc')}.surface.jsonl"
    side.write_text('{"ts": 1, "stack": []}\n')            # a frame written before the marker said so
    status, out = _post(_body(private=True, thread_id="web_k3j9x2ab", playback={"tap_at": 1.0}))
    assert status == 200 and out["ok"]
    j = _journal(d, out)
    assert j["private"] is True and j["turn_count"] == 1
    assert "turns" not in j and "thread_id" not in j and "thread_principal" not in j
    assert "hi" not in json.dumps(j)
    assert j["playback"] == {"tap_at": 1.0} and j["conv_id"] == "native-abc"
    assert not side.exists()
    assert hops == [("native-abc", out["call_id"])]           # the proxy still ends the call (it reduces, never sends)


def test_a_call_the_page_calls_private_is_marked_for_the_other_processes(gw, PS):
    d, _ = gw
    status, out = _post(_body(private=True))
    assert PS.call_state(["native-abc"]) == "private" and PS.call_state([out["call_id"]]) == "private"


@pytest.mark.parametrize("flag", ["true", 1, "yes", {"x": 1}])
def test_only_true_makes_a_call_private(gw, flag):
    d, _ = gw
    status, out = _post(_body(private=flag))
    j = _journal(d, out)
    assert j["turns"][0]["text"] == "hi" and "private" not in j and "private_hold" not in j


@pytest.mark.parametrize("which", ["conv", "journal"])
def test_a_call_the_marker_holds_keeps_no_turn(gw, PS, which):
    d, _ = gw
    PS.mark_calls(["native-abc" if which == "conv" else PS.journal_id("native-abc")], "app")
    status, out = _post(_body())
    j = _journal(d, out)
    assert j["private"] is True and "turns" not in j and "hi" not in json.dumps(j)


def test_an_unreadable_marker_holds_the_turns_and_sends_nothing(gw, PS, monkeypatch):
    d, hops = gw
    os.mkdir(PS.marker_path())                               # a directory: OSError on every read
    sent = []
    monkeypatch.setattr(G, "_notify_arturo_finalize", lambda c, i: asyncio.sleep(0, result=False))  # proxy down
    monkeypatch.setattr(G, "_fallback_direct_inject_voice_call", lambda call_id: sent.append(call_id) or asyncio.sleep(0))
    status, out = _post(_body())
    j = _journal(d, out)
    assert j["private_hold"] is True and j["turns"][0]["text"] == "hi"     # kept, never stripped on unknown
    assert "private" not in j and sent == []


def test_an_ordinary_call_with_the_proxy_down_still_falls_back(gw, monkeypatch):
    d, _ = gw
    sent = []
    monkeypatch.setattr(G, "_notify_arturo_finalize", lambda c, i: asyncio.sleep(0, result=False))
    monkeypatch.setattr(G, "_fallback_direct_inject_voice_call", lambda call_id: sent.append(call_id) or asyncio.sleep(0))
    status, out = _post(_body())
    assert sent == [out["call_id"]] and "private_hold" not in _journal(d, out)


def test_a_marker_read_that_raises_reads_unknown_never_ordinary(gw, PS, monkeypatch):
    monkeypatch.setattr(PS, "call_state", lambda *a, **k: (_ for _ in ()).throw(RecursionError("deep")))
    assert G._call_privacy("native-abc", "vc_client_x", 1.0) == "unknown"


def test_a_marker_that_is_not_utf8_holds_a_call_from_before(gw, PS):
    with open(PS.marker_path(), "wb") as f:
        f.write(b"\xff\xfe{")                               # repaired as corrupt: calls from before are UNKNOWN
    assert G._call_privacy("native-abc", "vc_client_x", 1.0) == "unknown"


# ---- the proxy-down fallback never sends a call not known to be ordinary ------------------------------------------
@pytest.fixture
def fallback(gw, monkeypatch):
    d, _ = gw
    from services.arturo import endcall
    sent = []
    monkeypatch.setattr(endcall, "inject_to_gm", lambda session, summary, marker, transcript=None:
                        (sent.append(transcript), (True, None))[1])

    def run(journal):
        cid = journal["call_id"]
        (d / f"{cid}.json").write_text(json.dumps(journal))
        asyncio.run(G._fallback_direct_inject_voice_call(cid))
        return sent
    return run


def _j(**extra):
    return {"call_id": _jid("native-abc"), "conv_id": "native-abc", "started_at": 1_800_000_000.0,
            "status": "ended", "source": "client", "turns": [{"role": "user", "text": "secret words", "ts": None}],
            **extra}


def test_fallback_sends_an_ordinary_call(fallback):
    assert len(fallback(_j())) == 1


@pytest.mark.parametrize("extra", [{"private": True}, {"private_hold": True}])
def test_fallback_never_sends_a_private_or_held_journal(fallback, extra):
    assert fallback(_j(**extra)) == []


def test_fallback_never_sends_a_call_the_marker_holds(fallback, PS):
    PS.mark_calls(["native-abc"], "app")
    assert fallback(_j()) == []


def test_fallback_never_sends_when_the_marker_cannot_be_read(fallback, PS):
    os.mkdir(PS.marker_path())
    assert fallback(_j()) == []


def test_fallback_never_sends_a_call_from_before_a_corrupt_recovery(fallback, PS):
    with open(PS.marker_path(), "w") as f:
        f.write("{broken")
    assert PS.recover_corrupt() is True                      # every call started before now is UNKNOWN
    assert fallback(_j(started_at=1.0)) == []


@pytest.mark.parametrize("probe", ["test-eltranscript-b-20270101T195745Z", "probe-1"])
def test_a_probe_calls_call_ended_writes_nothing_and_notifies_nothing(gw, probe):
    # 2027-01-01: a tagged test claim reached the owner as a "Voice call ended" notice + a call card. A probe
    # conversation id (call_journal.PROBE_PREFIXES) gets an ok with no journal, no finalize hop, no inject.
    d, hops = gw
    status, out = _post(_body(conv_id=probe, thread_id="web_k3j9x2ab"))
    assert status == 200 and out["ok"] and out.get("probe") is True
    assert list(d.glob("*.json")) == [] and hops == []
