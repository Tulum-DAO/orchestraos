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

class Resp(io.BytesIO):
    status = 200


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

    class FakeOpener:
        def open(self, req, timeout=None):
            asked.update(url=req.full_url, key=req.get_header("Xi-api-key"), timeout=timeout)
            return fetch()

    import urllib.request
    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: (asked.update(handlers=h), FakeOpener())[1])
    sr._default_socket_factory("cid-1")
    return dialed, asked


def test_the_session_opens_on_the_signed_url(monkeypatch):
    dialed, asked = _run(monkeypatch, lambda: Resp(json.dumps({"signed_url": SIGNED}).encode()))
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
        dialed, _ = _run(monkeypatch, lambda: Resp(json.dumps({"signed_url": bad}).encode()))
        assert dialed["url"].startswith("wss://api.elevenlabs.io/v1/convai/conversation?agent_id=")
        assert "evil" not in dialed["url"]



def test_the_fetch_never_follows_a_redirect(monkeypatch):
    dialed, asked = _run(monkeypatch, lambda: Resp(json.dumps({"signed_url": SIGNED}).encode()))
    assert sr._NoRedirect in asked["handlers"]
    assert sr._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://evil.example/") is None


def test_a_slow_fetch_is_cut_at_one_overall_deadline(monkeypatch):
    import time
    monkeypatch.setattr(sr, "_EL_SIGNED_DEADLINE_S", 0.3)

    def slow():
        time.sleep(3)
        return Resp(json.dumps({"signed_url": SIGNED}).encode())
    t = time.time()
    dialed, _ = _run(monkeypatch, slow)
    assert time.time() - t < 1.5
    assert dialed["url"].startswith("wss://api.elevenlabs.io/v1/convai/conversation?agent_id=")


def test_a_non_200_reply_falls_back(monkeypatch):
    class Bad(Resp):
        status = 403
    dialed, _ = _run(monkeypatch, lambda: Bad(json.dumps({"signed_url": SIGNED}).encode()))
    assert dialed["url"] != SIGNED
