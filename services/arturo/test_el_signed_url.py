"""RED-first: the relay opens ElevenLabs sessions through a SIGNED URL, so the agent can require auth.

With platform auth on, EL refuses a plain agent_id socket even with the xi-api-key header (measured 2027-01-01),
and accepts a URL from GET /v1/convai/conversation/get-signed-url. The relay fetches one per session; if the fetch
fails (or returns a non-EL URL) it falls back to today's plain URL + key header, which works only while the agent
is open."""
import io
import json
import sys
import types

from services.arturo import stream_relay as sr

SIGNED = "wss://api.elevenlabs.io/v1/convai/conversation?agent_id=a&conversation_signature=sig123"


class FakeWs:
    def __init__(self):
        self.sent = []

    def send(self, p):
        self.sent.append(p)

    def settimeout(self, v):
        pass

    def recv(self):
        return ""

    def close(self):
        pass


def _run(monkeypatch, fetch):
    dialed = {}

    def fake_create_connection(url, header=None, timeout=None):
        dialed.update(url=url, header=header or {})
        return FakeWs()

    monkeypatch.setitem(sys.modules, "websocket", types.SimpleNamespace(create_connection=fake_create_connection))
    monkeypatch.setattr(sr, "_el_api_key", lambda: "k")
    asked = {}

    def fake_urlopen(req, timeout=None):
        asked.update(url=req.full_url, key=req.get_header("Xi-api-key"), timeout=timeout)
        return fetch()
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    sr._default_socket_factory("cid-1")
    return dialed, asked


def test_the_session_opens_on_the_signed_url(monkeypatch):
    dialed, asked = _run(monkeypatch, lambda: io.BytesIO(json.dumps({"signed_url": SIGNED}).encode()))
    assert asked["url"].startswith("https://api.elevenlabs.io/v1/convai/conversation/get-signed-url?agent_id=")
    assert sr.EL_AGENT_ID in asked["url"] and asked["key"] == "k" and asked["timeout"] <= 10
    assert dialed["url"] == SIGNED


def test_a_failed_fetch_falls_back_to_the_plain_url_with_the_key(monkeypatch):
    def boom():
        raise OSError("network down")
    dialed, _ = _run(monkeypatch, boom)
    assert dialed["url"] == f"wss://api.elevenlabs.io/v1/convai/conversation?agent_id={sr.EL_AGENT_ID}"
    assert dialed["header"] == {"xi-api-key": "k"}


def test_a_signed_url_that_is_not_elevenlabs_is_never_dialed(monkeypatch):
    for bad in ("wss://evil.example/v1/convai/conversation?x=1", "ws://api.elevenlabs.io/x", "", None):
        dialed, _ = _run(monkeypatch, lambda: io.BytesIO(json.dumps({"signed_url": bad}).encode()))
        assert dialed["url"].startswith("wss://api.elevenlabs.io/v1/convai/conversation?agent_id=")
        assert "evil" not in dialed["url"]
