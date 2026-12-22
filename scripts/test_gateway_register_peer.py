"""The register peer's gateway routes (friday): /register/*, /transcripts/find|pull.

The REAL app runs (scope middleware, real DeviceStore); peer_api and transcripts_api are replaced by recorders so these
tests pin the wiring only: which verb each route needs, that the fleet bearer never holds those verbs, that the
principal handed over is the token's LABEL, that a Funnel request is refused, that a body is passed through as a dict
(bad JSON -> {}), and that a second live "friday" device cannot be minted. The modules' own rules have their own tests
(scripts/accountability/tests)."""
import asyncio
import json
import sys
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import scripts.watch_gateway as G  # noqa: E402
from scripts.device_tokens import (DEVICE_ONLY_VERBS, HTTP_MINTABLE, PEER_VERBS, DeviceStore,  # noqa: E402
                                   ScopeError, scopes_allow)

FLEET = "fleet-bearer-0123456789abcdef-for-tests"

GETS = {"/register/open": "register", "/register/cards": "register", "/register/ingest": "register",
        "/register/check": "register", "/register/obligation/ob_1": "register", "/register/item/it_1": "register",
        "/transcripts/find": "transcripts", "/transcripts/pull": "transcripts"}
POSTS = {"/register/commission": "commission", "/register/status": "commission", "/register/card": "commission",
         "/register/decide": "decide", "/register/obligation": "decide"}


class _Rec:
    """Stands in for peer_api / transcripts_api: every function records (name, principal, args) and answers 200."""
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def fn(principal, *a, **kw):
            self.calls.append((name, principal, a, kw))
            return 201 if name == "card" else 200, {"fn": name}
        return fn


@pytest.fixture
def box(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    tok = tmp_path / "gateway-token"
    tok.write_text(FLEET)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ORCHESTRA_DIR", str(data))
    monkeypatch.setattr(G, "TOKEN_FILE", tok)
    store = DeviceStore(data / "state" / "devices")
    _, friday = store.mint("friday", list(PEER_VERBS))
    _, reader = store.mint("friday-reader", ["register"])
    _, phone = store.mint("phone", ["read", "approve", "message"])
    rec = _Rec()
    monkeypatch.setattr(G, "_peer_api", lambda: rec)
    monkeypatch.setattr(G, "_transcripts_api", lambda: rec)
    return {"store": store, "friday": friday, "reader": reader, "phone": phone, "fleet": FLEET, "rec": rec}


def _call(box, method, path, token="friday", body=None, raw=None, headers=None, params=None):
    async def go():
        async with TestClient(TestServer(G.build_app())) as c:
            h = dict(headers or {})
            if token:
                h["Authorization"] = f"Bearer {box[token]}"
            kw = {"headers": h, "params": params or {}}
            if raw is not None:
                kw["data"] = raw
                h["Content-Type"] = "application/json"
            elif body is not None:
                kw["json"] = body
            r = await c.request(method, path, **kw)
            return r.status, await r.json()
    return asyncio.run(go())


def test_peer_verbs_are_device_only_and_never_minted_over_http():
    for v in PEER_VERBS:
        assert v in DEVICE_ONLY_VERBS and v not in HTTP_MINTABLE
        assert not scopes_allow(["*"], v), f"the fleet bearer must not hold {v}"


@pytest.mark.parametrize("path,verb", sorted({**GETS, **POSTS}.items()))
def test_every_route_declares_its_peer_verb(path, verb):
    method = "POST" if path in POSTS else "GET"
    canon = path.replace("/ob_1", "/{id}").replace("/it_1", "/{id}")
    assert G.ROUTE_SCOPES[(method, canon)] == verb


@pytest.mark.parametrize("path", sorted(GETS))
def test_gets_reach_the_module_with_the_token_label_as_principal(box, path):
    status, out = _call(box, "GET", path, params={"ref": "r1"} if "pull" in path else None)
    assert status == 200, out
    name, principal, a, kw = box["rec"].calls[-1]
    assert principal == "friday", "peer_api keys on the token's label, never its random id"


@pytest.mark.parametrize("path", sorted(POSTS))
def test_posts_pass_the_body_through(box, path):
    status, out = _call(box, "POST", path, body={"card_id": "apr_x", "shaw_quote": "yes"})
    assert status in (200, 201), out
    name, principal, a, kw = box["rec"].calls[-1]
    assert principal == "friday" and a == ({"card_id": "apr_x", "shaw_quote": "yes"},)


@pytest.mark.parametrize("raw", ["{not json", "[1, 2]", "\"text\""])
def test_a_body_that_is_not_a_json_object_reaches_the_module_as_empty(box, raw):
    status, _ = _call(box, "POST", "/register/decide", raw=raw)
    assert status == 200 and box["rec"].calls[-1][2] == ({},)


def test_query_arguments_are_mapped(box):
    _call(box, "GET", "/register/ingest", params={"hours": "6"})
    assert box["rec"].calls[-1][:2] == ("ingest_summary", "friday") and box["rec"].calls[-1][3] == {"hours": 6}
    _call(box, "GET", "/register/check", params={"person": "Ana", "what": "deck", "direction": "owed"})
    assert box["rec"].calls[-1][3] == {"person": "Ana", "what": "deck", "direction": "owed"}
    _call(box, "GET", "/register/obligation/ob_9")
    assert box["rec"].calls[-1][:3] == ("obligation", "friday", ("ob_9",))
    _call(box, "GET", "/transcripts/find", params={"person": "Ana", "limit": "5"})
    assert box["rec"].calls[-1][3] == {"person": "Ana", "limit": 5}
    _call(box, "GET", "/transcripts/pull", params={"ref": "rec_1", "mode": "span", "at": "12:30", "around_s": "60"})
    assert box["rec"].calls[-1][3] == {"ref": "rec_1", "mode": "span", "at": "12:30", "around_s": 60}


@pytest.mark.parametrize("path,params", [("/register/ingest", {"hours": "x"}), ("/transcripts/find", {"limit": "x"}),
                                         ("/transcripts/pull", {"ref": "r", "around_s": "x"})])
def test_a_non_number_is_a_400_before_the_module(box, path, params):
    status, _ = _call(box, "GET", path, params=params)
    assert status == 400 and box["rec"].calls == []


@pytest.mark.parametrize("token", ["fleet", "phone"])
def test_the_fleet_bearer_and_other_devices_are_forbidden(box, token):
    for path in GETS:
        assert _call(box, "GET", path, token=token)[0] == 403, path
    for path in POSTS:
        assert _call(box, "POST", path, token=token, body={})[0] == 403, path
    assert box["rec"].calls == []


def test_a_register_only_token_cannot_decide_or_commission(box):
    assert _call(box, "GET", "/register/open", token="reader")[0] == 200
    assert _call(box, "POST", "/register/decide", token="reader", body={})[0] == 403
    assert _call(box, "POST", "/register/card", token="reader", body={})[0] == 403
    assert _call(box, "GET", "/transcripts/find", token="reader")[0] == 403


def test_no_token_is_401(box):
    assert _call(box, "GET", "/register/open", token=None)[0] == 401


def test_a_funnel_request_is_not_found(box):
    status, _ = _call(box, "GET", "/register/open", headers={"Tailscale-Funnel-Request": "?1"})
    assert status == 404 and box["rec"].calls == []
    status, _ = _call(box, "POST", "/register/decide", body={}, headers={"Tailscale-Funnel-Request": "?1"})
    assert status == 404 and box["rec"].calls == []


def test_a_peer_outside_loopback_and_tailnet_is_not_found(box, monkeypatch):
    monkeypatch.setattr(G, "_agent_file_peer", lambda r: "203.0.113.9")
    assert _call(box, "GET", "/register/open")[0] == 404 and box["rec"].calls == []


def test_a_module_failure_is_a_500_without_details(box, monkeypatch):
    class Boom:
        def open_obligations(self, p):
            raise RuntimeError("secret detail")
    monkeypatch.setattr(G, "_peer_api", lambda: Boom())
    status, out = _call(box, "GET", "/register/open")
    assert status == 500 and "secret detail" not in json.dumps(out)


def test_a_second_live_friday_device_cannot_be_minted(box):
    with pytest.raises(ScopeError):
        box["store"].mint("friday", ["register"])
    with pytest.raises(ScopeError):
        box["store"].mint("  friday ", ["register"])
    fid = next(r["id"] for r in box["store"]._all() if r["label"] == "friday")
    assert box["store"].revoke(fid)
    box["store"].mint("friday", ["register"])          # after revoking the old one, a re-mint works
    box["store"].mint("phone", ["read"])               # ordinary labels may repeat, as before
    box["store"].mint("phone", ["read"])


def test_concurrent_mints_of_a_peer_label_make_one_device(tmp_path):
    import threading
    st = DeviceStore(tmp_path / "devices")
    made, refused = [], []

    def go():
        try:
            made.append(st.mint("friday", ["register"]))
        except ScopeError:
            refused.append(1)
    ts = [threading.Thread(target=go) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(made) == 1 and len(refused) == 7


def test_hours_is_read_only_by_the_ingest_route(box):
    assert _call(box, "GET", "/register/check", params={"hours": "x", "person": "Ana"})[0] == 200


def test_the_real_modules_load_as_one_copy():
    """The routes import accountability.* the way the modules import each other (scripts/ on sys.path)."""
    import importlib
    pa = importlib.import_module("accountability.peer_api")
    ta = importlib.import_module("accountability.transcripts_api")
    assert G._peer_api() is pa and G._transcripts_api() is ta
