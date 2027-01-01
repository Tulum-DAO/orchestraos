"""A NEW relay conversation whose chosen vendor cannot serve runs on the next vendor that can (Hume, then ElevenLabs)
for that call only: one spoken line says so, the app is told, a miss row is filed, and the stored preference is never
changed. With no vendor that can serve, the call is refused visibly with the chosen vendor's reason."""
import json
import time

from services.arturo import stream_relay as sr
from services.arturo.test_stream_relay_hume import FakeHumeSocket, _wait

OUT = "OpenAI is out of credit"


def _manager(tmp_path, monkeypatch, blocked, chosen="openai"):
    monkeypatch.setenv(sr.MISSES_ENV, str(tmp_path / "misses.jsonl"))
    socks, opened = [], []

    def hume_factory(cid, resumed_chat_group_id=None):
        s = FakeHumeSocket()
        socks.append(s)
        return s

    def openai_factory(*a, **k):
        opened.append("openai")
        raise AssertionError("never opened: it cannot serve")
    m = sr.RelayManager(factories={"hume": hume_factory, "openai": openai_factory}, vendor_fn=lambda: chosen,
                        vendor_check=lambda v: blocked.get(v, ""))
    return m, socks, opened


def test_an_openai_call_out_of_credit_runs_on_hume_and_says_so(tmp_path, monkeypatch):
    m, socks, opened = _manager(tmp_path, monkeypatch, {"openai": OUT})
    try:
        assert m.feed_audio("c1", b"\x00" * 10) == {"ok": True}
        assert m._holders["c1"].vendor == "hume" and opened == []
        ev = [e for e in m.buffer.since("c1", 0)[0] if isinstance(e, dict) and e.get("type") == "vendor_fallback"]
        assert ev and ev[0]["from"] == "openai" and ev[0]["to"] == "hume"
        assert ev[0]["message"] == "OpenAI is out of credit, so this call uses Hume."
        row = json.loads((tmp_path / "misses.jsonl").read_text().splitlines()[0])
        assert row["outcome"] == "vendor_fallback" and row["call_id"] == "c1" and "openai" in row["why"]
        assert _wait(lambda: socks and any(x.get("type") == "assistant_input"
                                           and x.get("text") == ev[0]["message"] for x in socks[0].sent), timeout=5)
        assert m.vendor_fn() == "openai"                              # the stored preference is untouched
        assert m.feed_audio("c1", b"\x00" * 10) == {"ok": True}       # later chunks: the same call, no second note
        assert len((tmp_path / "misses.jsonl").read_text().splitlines()) == 1
    finally:
        m.shutdown()


def test_a_cached_live_refusal_of_the_chosen_vendor_falls_back_too(tmp_path, monkeypatch):
    m, _socks, _ = _manager(tmp_path, monkeypatch, {})
    try:
        m.record_vendor_refusal("openai", "openai: insufficient quota: switch vendor in Settings")
        assert m.feed_audio("c2", b"\x00" * 10) == {"ok": True} and m._holders["c2"].vendor == "hume"
    finally:
        m.shutdown()


def test_no_vendor_that_can_serve_refuses_the_call_with_the_chosen_vendors_reason(tmp_path, monkeypatch):
    m, socks, _ = _manager(tmp_path, monkeypatch, {"openai": OUT, "hume": "Hume is out of credit",
                                                   "elevenlabs": "missing ELEVENLABS_API_KEY"})
    try:
        assert m.feed_audio("c3", b"\x00" * 10) == {"ok": False, "error": "vendor_unavailable", "message": OUT}
        assert "c3" not in m._holders and socks == [] and not (tmp_path / "misses.jsonl").exists()
    finally:
        m.shutdown()


def test_a_working_chosen_vendor_is_used_as_before(tmp_path, monkeypatch):
    m, socks, _ = _manager(tmp_path, monkeypatch, {}, chosen="hume")
    try:
        assert m.feed_audio("c4", b"\x00" * 10) == {"ok": True} and m._holders["c4"].vendor == "hume"
        time.sleep(0.2)
        assert not (tmp_path / "misses.jsonl").exists()
        assert not any(x.get("type") == "assistant_input" for s in socks for x in s.sent)
    finally:
        m.shutdown()


def test_a_manager_built_with_injected_sockets_never_falls_back_to_a_real_one(monkeypatch):
    # Tests that hand the relay their own sockets mean "only these vendors exist": a blocked vendor is refused,
    # never swapped for a default factory that dials the real vendor.
    dialed = []
    monkeypatch.setattr(sr, "_default_socket_factory", lambda cid: dialed.append("elevenlabs"))
    monkeypatch.setattr(sr, "hume_socket_factory", lambda *a, **k: dialed.append("hume"))
    for chosen, kw in (("elevenlabs", {"socket_factory": lambda cid: FakeHumeSocket()}),
                       ("hume", {"factories": {"hume": lambda cid, resumed_chat_group_id=None: FakeHumeSocket()},
                                 "vendor_fn": lambda: "hume"})):
        m = sr.RelayManager(vendor_check=lambda v, c=chosen: "out of credit" if v == c else "", **kw)
        try:
            r = m.feed_audio("c1", b"\x00" * 10)
            assert r["ok"] is False and r["error"] == "vendor_unavailable"
        finally:
            m.shutdown()
    assert dialed == []


def test_the_live_manager_falls_back_across_every_vendor():
    m = sr.RelayManager()
    try:
        assert m.fallback_order == sr.FALLBACK_ORDER
    finally:
        m.shutdown()


def test_with_hume_and_elevenlabs_injected_a_blocked_hume_falls_through_to_elevenlabs(tmp_path, monkeypatch):
    import threading
    monkeypatch.setenv(sr.MISSES_ENV, str(tmp_path / "misses.jsonl"))
    dialed = []

    class FakeElSocket:
        def __init__(self):
            self.closed = threading.Event()

        def send(self, payload):
            pass

        def recv(self):
            self.closed.wait(5)
            raise RuntimeError("closed")

        def close(self):
            self.closed.set()

    def el_factory(cid):
        dialed.append("elevenlabs")
        return FakeElSocket()

    def hume_factory(cid, resumed_chat_group_id=None):
        dialed.append("hume")
        return FakeHumeSocket()
    m = sr.RelayManager(socket_factory=el_factory, factories={"hume": hume_factory}, vendor_fn=lambda: "openai",
                        vendor_check=lambda v: {"openai": OUT, "hume": "Hume is out of credit"}.get(v, ""))
    try:
        assert m.feed_audio("c5", b"\x00" * 10) == {"ok": True} and m._holders["c5"].vendor == "elevenlabs"
        assert _wait(lambda: dialed) and dialed[0] == "elevenlabs" and "hume" not in dialed
        ev = [e for e in m.buffer.since("c5", 0)[0] if isinstance(e, dict) and e.get("type") == "vendor_fallback"]
        assert ev and ev[0]["from"] == "openai" and ev[0]["to"] == "elevenlabs"
    finally:
        m.shutdown()
