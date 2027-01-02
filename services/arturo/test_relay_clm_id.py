"""RED-first: relay ElevenLabs calls carry OUR call id into every custom-LLM request.

ElevenLabs' custom-LLM callbacks on relay calls carry no conversation id (smoke-proven, see
RelayManager.sole_live), so the warm voice pool never keys a relay call (it needs the id) and the
caller record is never resolved. With ARTURO_RELAY_CLM_ID=1 the relay sends
conversation_initiation_client_data {custom_llm_extra_body: {conversation_id: <our cid>}} right after
the EL socket opens; ElevenLabs passes it to the custom LLM as `elevenlabs_extra_body`, and
_clm_conversation_id reads it. Flag off (default): the relay sends nothing new."""
import importlib.util
import json
import pathlib
import sys
import types

from services.arturo import stream_relay as sr


def _load_proxy():
    spec = importlib.util.spec_from_file_location(
        "arturo_proxy_clm_id", pathlib.Path("services/arturo/arturo-proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeWs:
    def __init__(self):
        self.sent = []

    def send(self, payload):
        self.sent.append(payload)

    def settimeout(self, v):
        pass

    def recv(self):
        return ""

    def close(self):
        pass


def _dial(monkeypatch, env):
    captured = {}

    def fake_create_connection(url, header=None, timeout=None, **kw):
        captured["ws"] = FakeWs()
        return captured["ws"]

    monkeypatch.setitem(sys.modules, "websocket", types.SimpleNamespace(create_connection=fake_create_connection))
    monkeypatch.setattr(sr, "_el_api_key", lambda: "x")
    monkeypatch.setattr(sr, "_el_signed_url", lambda key: None)     # never a real signed-URL fetch in tests
    if env is None:
        monkeypatch.delenv("ARTURO_RELAY_CLM_ID", raising=False)
    else:
        monkeypatch.setenv("ARTURO_RELAY_CLM_ID", env)
    sr._default_socket_factory(CID)
    return captured["ws"].sent


def _dial_created(monkeypatch, env):
    if sr.clm_token_for(CID) is None:
        sr.mint_clm_token(CID)                       # RelayManager created the call
    return _dial(monkeypatch, env)


CID = "00000000-0000-0000-0000-000000000001"


def _live_relay(*cids):
    import threading
    relay = sr.RelayManager.__new__(sr.RelayManager)
    relay._lock = threading.Lock()
    relay._surface = {c: {} for c in cids}
    relay._el_map = {}
    relay._tombstones = {}
    relay.tombstone_ttl_s = 60
    return relay


def test_flag_on_sends_our_call_id_and_its_token_first(monkeypatch):
    sent = _dial_created(monkeypatch, "1")
    assert len(sent) == 1
    msg = json.loads(sent[0])
    assert msg["type"] == "conversation_initiation_client_data"
    body = msg["custom_llm_extra_body"]
    assert body["conversation_id"] == CID and len(body["call_token"]) >= 24
    assert sr.clm_token_ok(CID, body["call_token"])
    sr.drop_clm_token(CID)


def test_a_reconnect_of_the_same_call_reuses_its_token_and_calls_differ(monkeypatch):
    a = json.loads(_dial_created(monkeypatch, "1")[0])["custom_llm_extra_body"]["call_token"]
    b = json.loads(_dial(monkeypatch, "1")[0])["custom_llm_extra_body"]["call_token"]
    assert a == b and sr.mint_clm_token("other-call") != a
    sr.drop_clm_token(CID)
    sr.drop_clm_token("other-call")


def test_flag_off_sends_nothing(monkeypatch):
    assert _dial_created(monkeypatch, None) == []
    assert _dial_created(monkeypatch, "0") == []
    sr.drop_clm_token(CID)


def test_proxy_believes_the_extra_body_id_only_with_the_live_calls_token():
    mod = _load_proxy()
    relay = _live_relay("our-cid-1")
    tok = sr.mint_clm_token("our-cid-1")
    ok = {"elevenlabs_extra_body": {"conversation_id": "our-cid-1", "call_token": tok}}
    assert mod._clm_conversation_id(ok, {}, {}, verify=relay.verify_clm) == "our-cid-1"
    # forged: right call id, no token / a wrong token / another call's token
    other = sr.mint_clm_token("their-cid")
    for bad_tok in (None, "", "x" * 32, other):
        forged = {"elevenlabs_extra_body": {"conversation_id": "our-cid-1", "call_token": bad_tok}}
        assert mod._clm_conversation_id(forged, {}, {}, verify=relay.verify_clm) == ""
    # no verifier (no relay in this process): never believed
    assert mod._clm_conversation_id(ok, {}, {}) == ""
    sr.drop_clm_token("our-cid-1")
    sr.drop_clm_token("their-cid")


def test_a_token_from_an_ended_call_is_refused():
    mod = _load_proxy()
    relay = _live_relay("our-cid-2")
    tok = sr.mint_clm_token("our-cid-2")
    body = {"elevenlabs_extra_body": {"conversation_id": "our-cid-2", "call_token": tok}}
    assert mod._clm_conversation_id(body, {}, {}, verify=relay.verify_clm) == "our-cid-2"
    relay._surface.pop("our-cid-2")                  # the call ended (RelayManager.end drops the token too)
    sr.drop_clm_token("our-cid-2")
    assert mod._clm_conversation_id(body, {}, {}, verify=relay.verify_clm) == ""
    relay._surface["our-cid-2"] = {}                 # even if the id comes back live, the old token is dead
    assert mod._clm_conversation_id(body, {}, {}, verify=relay.verify_clm) == ""


def test_end_drops_the_token_and_the_ended_call_is_refused():
    """A real RelayManager.end(): the token of the ended call never names a call again (replay refused)."""
    mod = _load_proxy()
    m = sr.RelayManager(socket_factory=lambda cid: None)
    try:
        with m._lock:
            m._surface["our-cid-3"] = {}
        tok = sr.mint_clm_token("our-cid-3")
        body = {"elevenlabs_extra_body": {"conversation_id": "our-cid-3", "call_token": tok}}
        assert mod._clm_conversation_id(body, {}, {}, verify=m.verify_clm) == "our-cid-3"
        m.end("our-cid-3")
        assert not sr.clm_token_ok("our-cid-3", tok)
        with m._lock:
            m._surface["our-cid-3"] = {}                # a reused id is live again: the old token is still dead
        assert mod._clm_conversation_id(body, {}, {}, verify=m.verify_clm) == ""
    finally:
        getattr(m, "shutdown", lambda: None)()


def test_a_body_id_still_wins_and_a_bad_extra_body_is_ignored():
    mod = _load_proxy()
    relay = _live_relay("ours")
    assert mod._clm_conversation_id({"system__conversation_id": "el1",
                                     "elevenlabs_extra_body": {"conversation_id": "ours"}}, {}, {},
                                    verify=relay.verify_clm) == "el1"
    for bad in ("x", ["a"], {"conversation_id": None}, {"conversation_id": ""}, None):
        assert mod._clm_conversation_id({"elevenlabs_extra_body": bad}, {}, {}, verify=relay.verify_clm) == ""


def test_our_id_resolves_a_live_relay_call_exactly():
    """Our own id passes RelayManager.resolve() for a live call: the warm key and the caller record both use it."""
    relay = _live_relay("our-cid-1")
    assert relay.resolve("our-cid-1") == "our-cid-1"
    assert relay.resolve("someone-else") is None


def test_a_valid_token_for_a_call_that_is_not_live_is_refused():
    """The token alone is not enough: the id must be a live relay call in THIS relay (not ended, not tombstoned)."""
    mod = _load_proxy()
    relay = _live_relay()                                   # no live calls
    tok = sr.mint_clm_token("ghost-cid")
    body = {"elevenlabs_extra_body": {"conversation_id": "ghost-cid", "call_token": tok}}
    assert mod._clm_conversation_id(body, {}, {}, verify=relay.verify_clm) == ""
    relay._surface["ghost-cid"] = {}
    relay._tombstones["ghost-cid"] = __import__("time").time()   # ended moments ago
    assert mod._clm_conversation_id(body, {}, {}, verify=relay.verify_clm) == ""
    sr.drop_clm_token("ghost-cid")



def test_a_socket_that_opens_after_end_names_nothing_and_mints_nothing(monkeypatch):
    """codex r1 #3: a connect that completes after end() must not mint a fresh token for the ended call."""
    sr.mint_clm_token(CID)
    sr.drop_clm_token(CID)                           # end()
    assert _dial(monkeypatch, "1") == []
    assert sr.clm_token_for(CID) is None


def test_a_malformed_token_is_refused_without_raising():
    """codex r1 #1: a JSON-escaped lone surrogate (or any non-ASCII) must not crash verification."""
    sr.mint_clm_token("our-cid-5")
    for bad in ("\ud800", "é" * 32, 12345, ["x"]):
        assert sr.clm_token_ok("our-cid-5", bad) is False
    sr.drop_clm_token("our-cid-5")


def test_a_long_live_call_keeps_its_token_while_other_calls_come_and_go(monkeypatch):
    """codex r1 #2: no time-based expiry; minting other calls never drops a live call's token."""
    tok = sr.mint_clm_token("long-call")
    import time as _t
    monkeypatch.setattr(_t, "time", lambda: 10 ** 10)   # far in the future
    for k in range(50):
        sr.mint_clm_token(f"other-{k}")
        sr.drop_clm_token(f"other-{k}")
    assert sr.clm_token_ok("long-call", tok)
    sr.drop_clm_token("long-call")


def test_relay_creation_mints_the_token_before_any_socket():
    m = sr.RelayManager(socket_factory=lambda cid: (_ for _ in ()).throw(RuntimeError("no socket in tests")))
    try:
        m.feed_audio("created-cid", b"\x00" * 320, surface_device="test")
        assert sr.clm_token_for("created-cid") is not None
        m.end("created-cid")
        assert sr.clm_token_for("created-cid") is None
    finally:
        getattr(m, "shutdown", lambda: None)()



def test_no_live_token_is_ever_evicted_by_table_size():
    """codex r2: no size cap evicts a live call's token."""
    tok = sr.mint_clm_token("oldest-live")
    for k in range(12000):
        sr.mint_clm_token(f"bulk-{k}")
    assert sr.clm_token_ok("oldest-live", tok)
    for k in range(12000):
        sr.drop_clm_token(f"bulk-{k}")
    sr.drop_clm_token("oldest-live")
