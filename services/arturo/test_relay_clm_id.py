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

    def fake_create_connection(url, header=None, timeout=None):
        captured["ws"] = FakeWs()
        return captured["ws"]

    monkeypatch.setitem(sys.modules, "websocket", types.SimpleNamespace(create_connection=fake_create_connection))
    monkeypatch.setattr(sr, "_el_api_key", lambda: "x")
    if env is None:
        monkeypatch.delenv("ARTURO_RELAY_CLM_ID", raising=False)
    else:
        monkeypatch.setenv("ARTURO_RELAY_CLM_ID", env)
    sr._default_socket_factory("3F5D7981-AAAA-BBBB-CCCC-000000000001")
    return captured["ws"].sent


def test_flag_on_sends_our_call_id_as_custom_llm_extra_body_first(monkeypatch):
    sent = _dial(monkeypatch, "1")
    assert len(sent) == 1
    msg = json.loads(sent[0])
    assert msg == {"type": "conversation_initiation_client_data",
                   "custom_llm_extra_body": {"conversation_id": "3F5D7981-AAAA-BBBB-CCCC-000000000001"}}


def test_flag_off_sends_nothing(monkeypatch):
    assert _dial(monkeypatch, None) == []
    assert _dial(monkeypatch, "0") == []


def test_proxy_reads_the_id_from_elevenlabs_extra_body():
    mod = _load_proxy()
    body = {"messages": [], "elevenlabs_extra_body": {"conversation_id": "our-cid-1"}}
    assert mod._clm_conversation_id(body, {}, {}) == "our-cid-1"


def test_a_body_id_still_wins_and_a_bad_extra_body_is_ignored():
    mod = _load_proxy()
    assert mod._clm_conversation_id({"system__conversation_id": "el1",
                                     "elevenlabs_extra_body": {"conversation_id": "ours"}}, {}, {}) == "el1"
    for bad in ("x", ["a"], {"conversation_id": None}, {"conversation_id": ""}, None):
        assert mod._clm_conversation_id({"elevenlabs_extra_body": bad}, {}, {}) == ""


def test_the_extra_body_id_resolves_a_live_relay_call_exactly():
    """Our own id passes RelayManager.resolve() for a live call: the warm key and the caller record both use it."""
    relay = sr.RelayManager.__new__(sr.RelayManager)
    import threading
    relay._lock = threading.Lock()
    relay._surface = {"our-cid-1": {}}
    relay._el_map = {}
    assert relay.resolve("our-cid-1") == "our-cid-1"
    assert relay.resolve("someone-else") is None
