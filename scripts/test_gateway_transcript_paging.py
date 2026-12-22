"""GET /transcript on the gateway: the watch pages a chat (before=) and asks for the conversation only (audience=user)
(gm 2026-12-22, Shaw defect: the watch's gm chat came up empty; 500 gm items were 772 KB raw).

  P1  before= reaches the API next to limit, capped at the API's own cursor length; absent, nothing extra is sent
  A1  audience=user leaves out every item and render_item the chat folds away (audience "agent") and keeps
      has_older / oldest_id, so the next page reads from the same cursor
  D1  without audience=user (or with any other value) the body is the API's, byte for byte as today
  W1  audience=user walks back the API's pages until it holds `limit` messages, the start of the chat, or the page /
      time cap, and answers in time order with the cursor where the walk stopped (gm: no wrist chatter)
  E1  an API error passes through unfiltered; the route still needs a token and an agent

A fake API on a real socket stands in for api/src/routes/chat-transcript.ts.
"""
import asyncio
import json
import time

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
    seen, answer = [], {"status": 200, "body": PAGE, "pages": None}

    async def transcript(request):
        seen.append({"agent": request.match_info["id"], **dict(request.query)})
        if answer["pages"] is not None:                 # {cursor or "": (status, body, delay_s)}
            status, body, delay = answer["pages"][request.query.get("before", "")]
            if delay:
                await asyncio.sleep(delay)
            return web.json_response(body, status=status)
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
    status, body, _ = _get(box, api, {"agent": "gm", "audience": "user", "limit": "3"})
    assert status == 200
    assert [i["uuid"] for i in body["items"]] == ["u1", "u6", "u7", "u8"]
    assert [r["kind"] for r in body["render_items"]] == ["user", "assistant"]
    assert body["has_older"] is True and body["oldest_id"] == "a35b~@75"
    assert {k: v for k, v in body.items() if k not in ("items", "render_items")} == \
        {k: v for k, v in PAGE.items() if k not in ("items", "render_items")}


def test_A1_audience_is_never_sent_to_the_api_and_pages_are_read_whole(box, api):
    api[1]["body"] = {**PAGE, "has_older": False}
    _get(box, api, {"agent": "gm", "audience": "user", "before": "c", "limit": "2"})
    assert api[0] == [{"agent": "gm", "limit": str(G.TRANSCRIPT_USER_PAGE_ITEMS), "before": "c"}]


# ------------------------------------------------------------------ W1: the server walks back for the wrist
def _page(n, older, cursor, users=1, work=3):
    """API page n: `work` folded items then `users` messages, oldest first; its oldest_id names page n+1."""
    items = [{"uuid": f"p{n}w{k}", "audience": "agent", "kind": "tool_use"} for k in range(work)]
    items += [{"uuid": f"p{n}u{k}", "audience": "user", "kind": "text"} for k in range(users)]
    return {"agent_id": "gm", "page": n, "has_older": older, "oldest_id": cursor, "items": items,
            "render_items": [{"kind": "tool", "audience": "agent"}] + [{"kind": f"r{n}", "audience": "user"}]}


def _chain(api, n, last_older=True, users=1, override=None):
    pages = {}
    for k in range(n):
        older = k < n - 1 or last_older
        pages["" if k == 0 else f"c{k}"] = (200, _page(k, older, f"c{k + 1}" if older else None, users), 0)
    pages.update(override or {})
    api[1]["pages"] = pages


def test_W1_it_walks_back_until_it_holds_limit_messages(box, api):
    _chain(api, 8)
    status, body, seen = _get(box, api, {"agent": "gm", "audience": "user", "limit": "3"})
    assert status == 200 and len(seen) == 3 and [q.get("before", "") for q in seen] == ["", "c1", "c2"]
    assert [i["uuid"] for i in body["items"]] == ["p2u0", "p1u0", "p0u0"], "time order: the oldest page first"
    assert [r["kind"] for r in body["render_items"]] == ["r2", "r1", "r0"]
    assert body["has_older"] is True and body["oldest_id"] == "c3", "the next request starts where the walk stopped"
    assert body["page"] == 0, "the newest page's other fields"


def test_W1_a_page_that_already_holds_limit_is_one_call(box, api):
    _chain(api, 8, users=5)
    _, body, seen = _get(box, api, {"agent": "gm", "audience": "user", "limit": "3"})
    assert len(seen) == 1 and len(body["items"]) == 5 and body["oldest_id"] == "c1"


def test_W1_the_start_of_the_chat_ends_the_walk(box, api):
    _chain(api, 2, last_older=False)
    _, body, seen = _get(box, api, {"agent": "gm", "audience": "user", "limit": "50"})
    assert len(seen) == 2 and len(body["items"]) == 2 and body["has_older"] is False and body["oldest_id"] is None


def test_W1_at_most_max_pages(box, api):
    _chain(api, 20, users=0)
    _, body, seen = _get(box, api, {"agent": "gm", "audience": "user", "limit": "3"})
    assert len(seen) == G.TRANSCRIPT_USER_MAX_PAGES
    assert body["items"] == [] and body["has_older"] is True and body["oldest_id"] == f"c{G.TRANSCRIPT_USER_MAX_PAGES}"


def test_W1_a_later_page_past_the_budget_returns_what_was_read(box, api, monkeypatch):
    monkeypatch.setattr(G, "TRANSCRIPT_USER_BUDGET_S", 0.4)
    _chain(api, 4, users=0, override={"c2": (200, _page(2, True, "c3"), 2.0)})
    t0 = time.monotonic()
    status, body, seen = _get(box, api, {"agent": "gm", "audience": "user", "limit": "3"})
    assert status == 200 and time.monotonic() - t0 < 1.8
    assert body["oldest_id"] == "c2", "the cursor of the last page read: page 2 is read next time"


def test_W1_a_later_page_that_fails_returns_what_was_read(box, api):
    _chain(api, 4, override={"c1": (500, {"error": "boom"}, 0)})
    status, body, _ = _get(box, api, {"agent": "gm", "audience": "user", "limit": "3"})
    assert status == 200 and [i["uuid"] for i in body["items"]] == ["p0u0"] and body["oldest_id"] == "c1"


def test_W1_an_error_envelope_on_a_later_page_never_reads_as_the_start_of_the_chat(box, api):
    # review r1 B1: the API answers errors 200 {error, has_older: false, oldest_id: null}
    err = {"agent_id": "gm", "items": [], "render_items": [], "error": "unknown cursor", "has_older": False,
           "oldest_id": None}
    _chain(api, 4, override={"c1": (200, err, 0)})
    status, body, _ = _get(box, api, {"agent": "gm", "audience": "user", "limit": "3"})
    assert status == 200 and body["has_older"] is True and body["oldest_id"] == "c1"
    assert [i["uuid"] for i in body["items"]] == ["p0u0"]


def test_W1_a_later_page_that_is_not_json_returns_what_was_read(box, api):
    seen, answer, make_app = api

    def make_bad():
        async def html(request):
            seen.append(dict(request.query))
            if request.query.get("before") == "c1":
                return web.Response(text="<html>500</html>", status=200, content_type="text/html")
            return web.json_response(_page(0, True, "c1"))
        bad = web.Application()
        bad.router.add_get("/api/agents/{id}/transcript", html)
        return bad
    status, body, _ = _get(box, (seen, answer, make_bad), {"agent": "gm", "audience": "user", "limit": "3"})
    assert status == 200 and body["oldest_id"] == "c1" and [i["uuid"] for i in body["items"]] == ["p0u0"]


def test_W1_a_first_page_slower_than_the_budget_is_still_answered(box, api, monkeypatch):
    monkeypatch.setattr(G, "TRANSCRIPT_USER_BUDGET_S", 0.2)
    _chain(api, 3, override={"": (200, _page(0, True, "c1"), 0.5)})
    status, body, seen = _get(box, api, {"agent": "gm", "audience": "user", "limit": "3"})
    assert status == 200 and len(seen) == 1 and body["oldest_id"] == "c1"


def test_W1_an_unknown_cursor_page_ends_the_walk(box, api):
    _chain(api, 1, override={"": (200, {**_page(0, True, "c1"), "error": "unknown cursor"}, 0)})
    _, body, seen = _get(box, api, {"agent": "gm", "audience": "user", "limit": "9"})
    assert len(seen) == 1 and body["error"] == "unknown cursor"


def test_A1_the_body_shrinks(box, api):
    big = {**PAGE, "has_older": False, "items": PAGE["items"] * 60}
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
