"""Gateway POST /agent-wake: the apps' way to wake a parked seat when its chat opens (#895 follow-up).

The apps reach only the gateway. It forwards to the API's POST /api/agents/:id/wake, answers within
AGENT_WAKE_FIRST_WAIT_S (the API's answer, or 202 "waking" while a long wake goes on), runs one wake per
seat at a time, and hands a finished result to the next poll. The API hop is stubbed: nothing reaches
:8888, tmux or a seat.
"""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import watch_gateway as G  # noqa: E402


class _Req:
    def __init__(self, headers=None, payload=None):
        self.headers = headers or {}
        self._payload = payload
        self.query = {}
        self.match_info = {}

    async def json(self):
        if self._payload is None:
            raise ValueError("bad json")
        return self._payload


def _auth():
    return {"Authorization": "Bearer secret_tok", "X-Actor": "app:ios"}


def _body(resp):
    return json.loads(resp.text)


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(G, "gateway_token", lambda: "secret_tok")
    monkeypatch.setattr(G, "_protected_cfg", lambda: {})
    G._agent_wakes.clear()
    yield
    G._agent_wakes.clear()


def _api(monkeypatch, answers, delay=0.0):
    calls = []

    async def fake(agent):
        calls.append(agent)
        await asyncio.sleep(delay)
        return answers(agent)
    monkeypatch.setattr(G, "_agent_wake_api", fake)
    return calls


def _wake(agent="dev-parked", headers=None):
    return G.handle_agent_wake(_Req(headers=_auth() if headers is None else headers, payload={"agent": agent}))


def test_requires_auth_and_a_safe_id(monkeypatch):
    calls = _api(monkeypatch, lambda a: (200, {"ok": True, "action": "not-parked"}))
    assert asyncio.run(_wake(headers={})).status == 401
    for bad in ["../x", "a b", "", "-flag", "x/y", "x" * 101]:
        assert asyncio.run(_wake(bad)).status == 400, bad
    assert calls == []


def test_not_parked_is_the_api_answer_at_once(monkeypatch):
    calls = _api(monkeypatch, lambda a: (200, {"ok": True, "action": "not-parked"}))
    resp = asyncio.run(_wake())
    assert resp.status == 200 and _body(resp) == {"ok": True, "action": "not-parked"}
    assert calls == ["dev-parked"]
    assert G._agent_wakes == {}


def test_a_long_wake_answers_202_then_a_poll_gets_the_result_once(monkeypatch):
    monkeypatch.setattr(G, "AGENT_WAKE_FIRST_WAIT_S", 0.1)
    calls = _api(monkeypatch, lambda a: (200, {"ok": True, "action": "resumed", "ms": 900}), delay=0.4)

    async def run():
        first = await _wake()
        second = await _wake()                      # while it runs: no second wake
        await asyncio.sleep(0.5)
        third = await _wake()                       # finished: the result, handed over once
        return first, second, third
    first, second, third = asyncio.run(run())
    assert first.status == 202 and _body(first)["action"] == "waking"
    assert second.status == 202
    assert third.status == 200 and _body(third)["action"] == "resumed"
    assert calls == ["dev-parked"]
    assert G._agent_wakes == {}


def test_a_failed_wake_passes_the_api_502_through(monkeypatch):
    _api(monkeypatch, lambda a: (502, {"ok": False, "action": "failed", "root": a, "error": "spawn failed"}))
    resp = asyncio.run(_wake())
    assert resp.status == 502 and _body(resp)["root"] == "dev-parked"


def test_an_unreachable_api_is_a_502_not_a_crash(monkeypatch):
    async def boom(agent):
        raise OSError("connection refused")
    monkeypatch.setattr(G, "_agent_wake_api", boom)
    resp = asyncio.run(_wake())
    assert resp.status == 502 and "api unreachable" in _body(resp)["error"]


def test_a_result_nobody_collected_expires(monkeypatch):
    monkeypatch.setattr(G, "AGENT_WAKE_FIRST_WAIT_S", 0.05)
    monkeypatch.setattr(G, "AGENT_WAKE_KEEP_S", 0.1)
    calls = _api(monkeypatch, lambda a: (200, {"ok": True, "action": "resumed", "ms": 1}), delay=0.15)

    async def run():
        await _wake()                               # 202, never polled again
        await asyncio.sleep(0.4)                    # finished and then expired
        return await _wake()                        # a fresh call: a fresh wake
    resp = asyncio.run(run())
    assert resp.status == 202                       # the fresh wake is running again
    assert calls == ["dev-parked", "dev-parked"]


def test_the_route_is_declared_with_the_message_verb():
    assert G.ROUTE_SCOPES[("POST", "/agent-wake")] == "message"


def test_a_result_nobody_collected_is_swept_by_any_later_call(monkeypatch):
    """grok r1 on #897: the keep time must bound the map, not only a repeat call for the same id."""
    monkeypatch.setattr(G, "AGENT_WAKE_FIRST_WAIT_S", 0.05)
    monkeypatch.setattr(G, "AGENT_WAKE_KEEP_S", 0.1)
    _api(monkeypatch, lambda a: (200, {"ok": True, "action": "resumed" if a == "dev-parked" else "not-parked"}),
         delay=0.0)

    async def slow_then_fast(agent):
        await asyncio.sleep(0.15 if agent == "dev-parked" else 0)
        return 200, {"ok": True, "action": "resumed" if agent == "dev-parked" else "not-parked"}
    monkeypatch.setattr(G, "_agent_wake_api", slow_then_fast)

    async def run():
        await _wake("dev-parked")                   # 202, never polled again
        await asyncio.sleep(0.4)                    # finished and past the keep time
        await _wake("other-seat")                   # a call for ANOTHER seat
    asyncio.run(run())
    assert "dev-parked" not in G._agent_wakes
