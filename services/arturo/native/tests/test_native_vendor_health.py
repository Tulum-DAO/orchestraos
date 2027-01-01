"""GPT-Live that cannot serve (the key is there, the credit is not) is refused BEFORE a call, in plain words: the
native health check says so (the API's /native/ready reads it), and a credit error a live call meets is recorded so
the next call is refused up front instead of failing mid-call."""
import json

from services.arturo import voice_vendor as vv
from services.arturo.native import server as srv
from services.arturo.native.tests.test_native import _client, _rejected_backend_call, _run, _server


def _health(tmp_path, monkeypatch):
    s = _server(tmp_path, monkeypatch)

    async def go():
        c = await _client(s)
        try:
            r = await c.get("/native/healthz")
            return await r.json()
        finally:
            await c.close()
    return _run(go())


def test_the_health_check_says_gpt_live_is_out_of_credit(tmp_path, monkeypatch):
    monkeypatch.setattr(vv._default, "creds", lambda k: "x")
    vv.record_failure("openai", 429, json.dumps({"error": {"code": "insufficient_quota"}}))
    body = _health(tmp_path, monkeypatch)
    assert body["ok"] is True and body["available"] is False
    assert body["reason"] == "OpenAI is out of credit" and body["unavailable_vendor"] == "openai"


def test_the_health_check_of_a_working_vendor_says_available(tmp_path, monkeypatch):
    monkeypatch.setattr(vv._default, "creds", lambda k: "x")
    body = _health(tmp_path, monkeypatch)
    assert body["available"] is True and "reason" not in body and "unavailable_vendor" not in body


def test_a_credit_error_in_a_call_is_recorded_for_the_next_call(tmp_path, monkeypatch):
    monkeypatch.setattr(vv._default, "creds", lambda k: "x")
    call, _closed = _rejected_backend_call(tmp_path, monkeypatch)
    call.on_frame("in", {"type": "error", "error": {"code": "insufficient_quota", "message": "You exceeded your quota"}})
    assert vv.unavailable_reason("openai") == "OpenAI is out of credit"
    notes = []
    while not call.out.empty():
        notes.append(call.out.get_nowait())
    assert any(isinstance(m, dict) and m.get("text") == "OpenAI is out of credit" for m in notes)


def test_a_rate_limit_in_a_call_is_not_recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(vv._default, "creds", lambda k: "x")
    call, _closed = _rejected_backend_call(tmp_path, monkeypatch)
    call.on_frame("in", {"type": "error", "error": {"code": "rate_limit_exceeded", "message": "slow"}})
    assert vv.unavailable_reason("openai") == "" and srv._record_provider_failure({"code": "x"}) == ""
