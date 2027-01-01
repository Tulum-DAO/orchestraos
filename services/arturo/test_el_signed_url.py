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
    status = 101

    def __init__(self):
        self.sent = []
        self.closed = False

    def getstatus(self):
        return self.status

    def send(self, p):
        self.sent.append(p)

    def settimeout(self, v):
        pass

    def recv(self):
        return ""

    def close(self):
        self.closed = True


def _run(monkeypatch, fetch):
    dialed = {}

    def fake_create_connection(url, header=None, timeout=None, **kw):
        dialed.update(url=url, header=header or {}, **kw)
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
    assert dialed["header"] == {}                    # the signature authenticates; the key never rides this dial
    assert dialed["redirect_limit"] == 0


def test_a_failed_fetch_falls_back_to_the_plain_url_with_the_key(monkeypatch):
    def boom():
        raise OSError("network down")
    dialed, _ = _run(monkeypatch, boom)
    assert dialed["url"] == f"wss://api.elevenlabs.io/v1/convai/conversation?agent_id={sr.EL_AGENT_ID}"
    assert dialed["header"] == {"xi-api-key": "k"}
    assert dialed["redirect_limit"] == 0             # never replay the key to a redirect target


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



def test_stuck_fetches_never_pile_up_threads(monkeypatch):
    import threading
    import time
    monkeypatch.setattr(sr, "_EL_SIGNED_DEADLINE_S", 0.2)
    monkeypatch.setattr(sr, "_EL_SIGNED_INFLIGHT", threading.BoundedSemaphore(2))
    gate = threading.Event()

    def stuck():
        gate.wait(5)
        return Resp(json.dumps({"signed_url": SIGNED}).encode())
    for _ in range(2):
        _run(monkeypatch, stuck)                      # two workers now stuck past the deadline
    before = threading.active_count()
    t = time.time()
    dialed, asked = _run(monkeypatch, stuck)
    assert time.time() - t < 0.15 and "url" not in asked     # no third fetch was even started
    assert threading.active_count() == before
    assert dialed["url"].startswith("wss://api.elevenlabs.io/v1/convai/conversation?agent_id=")
    gate.set()


def test_a_worker_that_cannot_start_falls_back(monkeypatch):
    import threading

    class NoThread(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")
    monkeypatch.setattr(sr.threading, "Thread", NoThread)
    sem = threading.BoundedSemaphore(2)
    monkeypatch.setattr(sr, "_EL_SIGNED_INFLIGHT", sem)
    dialed, _ = _run(monkeypatch, lambda: Resp(json.dumps({"signed_url": SIGNED}).encode()))
    assert dialed["url"] != SIGNED
    assert sem.acquire(blocking=False) and sem.acquire(blocking=False)   # the slot was given back



def test_a_redirect_reply_on_the_dial_is_closed_and_raised_never_a_hanging_socket(monkeypatch):
    """codex r3: redirect_limit=0 still returns a 'connected' socket on a 30x; only a 101 upgrade is a session."""
    import pytest
    made = []

    def fake_create_connection(url, header=None, timeout=None, **kw):
        ws = FakeWs()
        ws.status = 302
        made.append(ws)
        return ws
    monkeypatch.setitem(sys.modules, "websocket", types.SimpleNamespace(create_connection=fake_create_connection))
    monkeypatch.setattr(sr, "_el_api_key", lambda: "k")
    monkeypatch.setattr(sr, "_el_signed_url", lambda key: SIGNED)
    with pytest.raises(Exception) as e:
        sr._default_socket_factory("cid-1")
    assert "302" in str(e.value) and made[0].closed
