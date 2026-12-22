"""GET /transcript on the gateway: the watch pages a chat (before=) and asks for the conversation only (audience=user)
(gm 2026-12-22, Shaw defect: the watch's gm chat came up empty; 500 gm items were 772 KB raw).

  P1  before= reaches the API next to limit, capped at the API's own cursor length; absent, nothing extra is sent
  A1  audience=user leaves out every item and render_item the chat folds away (audience "agent") and keeps
      has_older / oldest_id, so the next page reads from the same cursor
  D1  without audience=user (or with any other value) the body is the API's, byte for byte as today
  E1  an API error passes through unfiltered; the route still needs a token and an agent

A fake API on a real socket stands in for api/src/routes/chat-transcript.ts.
"""
import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import scripts.watch_gateway as G
from test_gateway_person_instant import _headers, box  # noqa: F401  (fixture)

PAGE = {
    "agent_id": "gm", "session_id": "s1", "grammar_version": 2, "has_older": True, "oldest_id": "a35b~@75",
    "items": [
        {"uuid": "u1", "role": "user", "kind": "text", "audience": "user", "text": "how is the build?"},
        {"uuid": "u2", "role": "assistant", "kind": "thinking", "audience": "agent", "text": "..."},
        {"uuid": "u3", "role": "assistant", "kind": "tool_use", "audience": "agent", "text": "Bash"},
        {"uuid": "u4", "role": "user", "kind": "tool_result", "audience": "agent", "text": "ok"},
        {"uuid": "u5", "role": "user", "kind": "text", "audience": "agent", "text": "[MSG from x] mail"},
        {"uuid": "u6", "role": "assistant", "kind": "text", "audience": "user", "text": "green"},
        {"uuid": "u7", "kind": "rotation", "audience": "user"},
        {"uuid": "u8", "role": "assistant", "kind": "text", "text": "no audience field: kept"},
    ],
    "render_items": [
        {"kind": "user", "audience": "user"}, {"kind": "tool", "audience": "agent"},
        {"kind": "assistant", "audience": "user"},
    ],
}


@pytest.fixture
def api(monkeypatch):
    """A fake API: records each query, answers PAGE (or what the test sets)."""
    seen, answer = [], {"status": 200, "body": PAGE}

    async def transcript(request):
        seen.append({"agent": request.match_info["id"], **dict(request.query)})
        return web.json_response(answer["body"], status=answer["status"])

    def make_app():                                     # one per call: an app is bound to the loop that ran it
        app = web.Application()
        app.router.add_get("/api/agents/{id}/transcript", transcript)
        return app
    return seen, answer, make_app


def _get(box, api, query, auth=True):
    seen, answer, make_app = api

    async def go():
        async with TestServer(make_app()) as fake:
            G.API_URL = str(fake.make_url("")).rstrip("/")
            async with TestClient(TestServer(G.build_app())) as c:
                r = await c.get("/transcript", params=query, headers=_headers(box) if auth else {})
                return r.status, await r.text()
    old = G.API_URL
    try:
        status, text = asyncio.run(go())
    finally:
        G.API_URL = old
    return status, json.loads(text), seen


# ------------------------------------------------------------------ P1: before= reaches the API
def test_P1_before_reaches_the_api_next_to_limit(box, api):
    status, body, seen = _get(box, api, {"agent": "gm", "limit": "50", "before": "a35b~@75"})
    assert status == 200 and seen == [{"agent": "gm", "limit": "50", "before": "a35b~@75"}]


def test_P1_no_before_sends_nothing_extra(box, api):
    _get(box, api, {"agent": "gm"})
    assert api[0] == [{"agent": "gm", "limit": "120"}]


def test_P1_a_cursor_is_capped_at_the_apis_length(box, api):
    _get(box, api, {"agent": "gm", "before": "x" * 1000})
    assert api[0][0]["before"] == "x" * G.TRANSCRIPT_CURSOR_MAX


def test_P1_a_cursor_with_url_characters_arrives_intact(box, api):
    cur = "a35b5a94-6f0d&limit=999 #x~@75"
    _get(box, api, {"agent": "gm", "before": cur})
    assert api[0][0]["before"] == cur and api[0][0]["limit"] == "120"


# ------------------------------------------------------------------ A1: the conversation only
def test_A1_audience_user_keeps_the_conversation_and_the_cursor(box, api):
    status, body, _ = _get(box, api, {"agent": "gm", "audience": "user"})
    assert status == 200
    assert [i["uuid"] for i in body["items"]] == ["u1", "u6", "u7", "u8"]
    assert [r["kind"] for r in body["render_items"]] == ["user", "assistant"]
    assert body["has_older"] is True and body["oldest_id"] == "a35b~@75"
    assert {k: v for k, v in body.items() if k not in ("items", "render_items")} == \
        {k: v for k, v in PAGE.items() if k not in ("items", "render_items")}


def test_A1_audience_is_never_sent_to_the_api(box, api):
    _get(box, api, {"agent": "gm", "audience": "user", "before": "c"})
    assert api[0] == [{"agent": "gm", "limit": "120", "before": "c"}]


def test_A1_a_page_of_work_only_comes_back_empty_with_older_pages_named(box, api):
    api[1]["body"] = {**PAGE, "items": [i for i in PAGE["items"] if i.get("audience") == "agent"], "render_items": []}
    status, body, _ = _get(box, api, {"agent": "gm", "audience": "user"})
    assert status == 200 and body["items"] == [] and body["has_older"] is True and body["oldest_id"] == "a35b~@75"


def test_A1_the_body_shrinks(box, api):
    big = {**PAGE, "items": PAGE["items"] * 60}
    api[1]["body"] = big
    _, full, _ = _get(box, api, {"agent": "gm"})
    _, user, _ = _get(box, api, {"agent": "gm", "audience": "user"})
    assert len(json.dumps(user)) < len(json.dumps(full)) / 2


# ------------------------------------------------------------------ D1: default unchanged
@pytest.mark.parametrize("query", [{"agent": "gm"}, {"agent": "gm", "audience": "agent"}, {"agent": "gm", "audience": ""},
                                   {"agent": "gm", "audience": "USER"}])
def test_D1_without_audience_user_the_body_is_the_apis(box, api, query):
    status, body, _ = _get(box, api, query)
    assert status == 200 and body == PAGE


# ------------------------------------------------------------------ E1: errors and auth
def test_E1_an_api_error_passes_through_unfiltered(box, api):
    api[1].update(status=500, body={"items": [{"audience": "agent"}], "error": "boom"})
    status, body, _ = _get(box, api, {"agent": "gm", "audience": "user"})
    assert status == 500 and body == {"items": [{"audience": "agent"}], "error": "boom"}


def test_E1_no_token_is_401_and_the_api_is_not_asked(box, api):
    status, _, seen = _get(box, api, {"agent": "gm"}, auth=False)
    assert status == 401 and seen == []


def test_E1_no_agent_is_400(box, api):
    assert _get(box, api, {"before": "c"})[0] == 400


def test_E1_the_route_keeps_the_read_scope():
    assert G.ROUTE_SCOPES[("GET", "/transcript")] == "read"
