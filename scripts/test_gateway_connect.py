"""One-button Connect: the gateway pair (watch_gateway /connect/*, scripts/connect_flow.py).

Runs the REAL app (scope middleware included) against a scratch data dir, a scratch approvals db and a FakeGoogle
injected in process (connect_testkit.fenced). No live DB, no network, no real Google. The browser-binding cookie is
carried by hand (the test server is plain http, so a client cookie jar would drop a Secure cookie).
"""
import asyncio
import json
import logging
import os
import sqlite3
import sys
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import connect_testkit as K  # noqa: E402
import scripts.watch_gateway as G  # noqa: E402
import connect_flow as cf  # noqa: E402
import connect_store as cs  # noqa: E402

FLEET = {"id": "legacy", "label": "fleet", "scopes": ["*"]}
PHONE = {"id": "dev-phone", "label": "phone", "scopes": ["read", "approve", "owner"]}
ADMIN = {"id": "dev-admin", "label": "mac", "scopes": ["read", "approve", "admin"]}
APPROVER = {"id": "dev-svc", "label": "api-questionnaires", "scopes": ["read", "approve"]}
READER = {"id": "dev-read", "label": "quest", "scopes": ["read"]}
TOKENS = {"fleet": FLEET, "phone": PHONE, "admin": ADMIN, "approver": APPROVER, "read": READER}
FUNNEL = {"Tailscale-Funnel-Request": "?1"}


@pytest.fixture
def env(monkeypatch, tmp_path, caplog):
    e = K.fenced(monkeypatch, tmp_path)
    monkeypatch.setattr(G, "_connect_rate", {})
    monkeypatch.setattr(G, "resolve_principal",
                        lambda request: TOKENS.get(request.headers.get("Authorization", "")[len("Bearer "):]))
    monkeypatch.setattr(G, "_perm_pseudo_rows", lambda: [])
    caplog.set_level(logging.DEBUG)
    e["caplog"] = caplog
    return e


def _call(method, path, token="phone", headers=None, body=None):
    """(status, parsed body or text, response headers as a list of (k, v))."""
    async def go():
        async with TestClient(TestServer(G.build_app()), cookie_jar=aiohttp.DummyCookieJar()) as c:
            h = dict(headers or {})
            if token:
                h["Authorization"] = f"Bearer {token}"
            r = await c.request(method, path, headers=h, data=body, allow_redirects=False)
            raw = await r.read()
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = raw.decode("utf-8", "replace")
            return r.status, parsed, list(r.headers.items())
    return asyncio.run(go())


def _hdr(headers, name):
    return [v for k, v in headers if k.lower() == name.lower()]


def _path(url):
    p = urlsplit(url)
    return p.path + ("?" + p.query if p.query else "")


def _start(rid, token="phone", client=None):
    body = {"card": rid, **({"client": client} if client else {})}
    return _call("POST", "/connect/google/start", token=token, body=json.dumps(body))


def _launch(env, rid, client=None):
    """POST start, then GET the launch URL: (auth URL, state, cookie, episode id)."""
    st, body, _ = _start(rid, client=client)
    assert st == 200, body
    assert body["launch_url"].startswith(K.BASE + "/connect/google/start?t=")
    st, _txt, h = _call("GET", _path(body["launch_url"]), token=None)
    assert st == 302, _txt
    loc = _hdr(h, "Location")[0]
    cookie = _hdr(h, "Set-Cookie")[0]
    value = cookie.split(";", 1)[0].split("=", 1)[1]
    state = parse_qs(urlsplit(loc).query)["state"][0]
    env["google"].pending_nonce = env["google"].nonce_of(loc)
    return loc, state, value, body["episode"]


def _callback(state, cookie, code=K.SENTINEL_CODE, extra=""):
    q = f"code={code}&state={state}{extra}"
    headers = {"Cookie": f"{cs.COOKIE_NAME}={cookie}"} if cookie is not None else {}
    return _call("GET", f"/connect/google/callback?{q}", token=None, headers=headers)


def _audit(env):
    p = env["root"] / "audit.jsonl"
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def _callbacks(env):
    return [a for a in _audit(env) if a["event"] == "connect_callback"]


# ---- POST /connect/<provider>/start ---------------------------------------------------------------------

def test_start_needs_approve(env):
    rid = K.card(env["store"])
    assert _start(rid, token=None)[0] == 401
    st, body, _ = _start(rid, token="read")
    assert st == 403 and body["needed_scope"] == "approve"


@pytest.mark.parametrize("token,allowed", [("fleet", True), ("phone", True), ("admin", True), ("approver", False),
                                           ("read", False)])
def test_start_and_secret_submit_take_the_same_operator_rule(env, token, allowed):
    """One rule for both (fleet lead ruling A): the fleet bearer or a device holding owner or admin. A service token
    with approve is refused by both, before anything is read or minted."""
    import secret_store as ss
    rid = K.card(env["store"])
    st, body, _ = _start(rid, token=token)
    assert (st == 200) is allowed, (token, st, body)
    if not allowed and st != 401:
        assert body["error"] in ("not_admin", "forbidden")
    form = ss.request(seat=K.SEAT, name="OTHER_SECRET", kind="password", label="x", purpose="", store=env["store"])
    st2, body2, _ = _call("POST", "/secret-submit", token=token,
                          body=json.dumps({"card_id": form, "fields": {"value": "v-example"}}))
    assert (st2 != 403) is allowed, (token, st2, body2)


def test_start_mints_a_launch_url_and_audits_without_it(env):
    rid = K.card(env["store"])
    st, body, _ = _start(rid)
    assert st == 200 and body["episode"].startswith("cep_") and body["expires_at"]
    t = parse_qs(urlsplit(body["launch_url"]).query)["t"][0]
    started = [a for a in _audit(env) if a["event"] == "connect_started"]
    assert started and started[-1]["episode"] == body["episode"] and started[-1]["scopes"] == ["gmail.readonly"]
    assert started[-1]["device"] == "dev-phone:phone" and started[-1]["seat"] == K.SEAT
    assert t not in (env["root"] / "audit.jsonl").read_text()


def test_start_refuses_what_is_not_a_live_connect_card(env):
    plain = env["store"].create(from_agent=K.SEAT, question="q", worker_kind="pane", options=["ok"])
    assert _start(plain)[0] == 404
    assert _start("apr_nope")[0] == 404
    assert _start("../x")[0] == 404
    assert _start(K.card(env["store"], expires_in_s=-5))[0] == 410
    st, body, _ = _call("POST", "/connect/google/start", body="not json")
    assert st == 400 and body["error"] == "bad_body"


def test_start_without_a_base_url_or_a_client_is_refused_before_anything_is_minted(env, monkeypatch):
    rid = K.card(env["store"])
    monkeypatch.delenv("ORCHESTRA_CONNECT_BASE_URL")
    st, body, _ = _start(rid)
    assert st == 503 and body["error"] == "not_configured"
    monkeypatch.setenv("ORCHESTRA_CONNECT_BASE_URL", K.BASE)
    rid2 = K.card(env["store"], client="GOOGLE_CLIENT_NONE")
    st, body, _ = _start(rid2)
    assert st == 503 and body["error"] == "client_missing"
    assert not [a for a in _audit(env) if a["event"] == "connect_started"]


# ---- GET /connect/<provider>/start?t= ------------------------------------------------------------------

def test_launch_redirects_to_google_with_pkce_and_sets_the_binding_cookie(env):
    rid = K.card(env["store"])
    loc, state, cookie, ep_id = _launch(env, rid)
    q = {k: v[0] for k, v in parse_qs(urlsplit(loc).query).items()}
    assert loc.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert q["redirect_uri"] == K.BASE + "/connect/google/callback" and q["client_id"] == K.CLIENT_ID
    assert q["code_challenge_method"] == "S256" and q["login_hint"] == K.ACCOUNT and q["hd"] == K.HD
    ep = cs.get(ep_id)
    assert q["code_challenge"] == cs.pkce_challenge(ep["verifier"]) and ep["verifier"] not in loc
    assert cookie == cs.cookie_value(state)


def test_the_cookie_is_host_only_secure_httponly_lax(env):
    rid = K.card(env["store"])
    st, body, _ = _start(rid)
    st, _t, h = _call("GET", _path(body["launch_url"]), token=None)
    c = _hdr(h, "Set-Cookie")[0]
    low = c.lower()
    assert c.startswith("__Host-connect=") and "secure" in low and "httponly" in low
    assert "samesite=lax" in low and "path=/" in low and "domain" not in low


def test_a_launch_token_is_single_use(env):
    rid = K.card(env["store"])
    st, body, _ = _start(rid)
    assert _call("GET", _path(body["launch_url"]), token=None)[0] == 302
    st, txt, h = _call("GET", _path(body["launch_url"]), token=None)
    assert st == 400 and not _hdr(h, "Location")


def test_a_launch_token_expires(env, monkeypatch):
    rid = K.card(env["store"])
    st, body, _ = _start(rid)
    real = cs._now
    monkeypatch.setattr(cs, "_now", lambda: real() + cs.LAUNCH_TTL_S + 1)
    st, _t, h = _call("GET", _path(body["launch_url"]), token=None)
    assert st == 410 and not _hdr(h, "Location")
    assert _callbacks(env)[-1]["result"] == "expired"


def test_an_unknown_launch_token_or_a_bad_query_is_refused(env):
    assert _call("GET", "/connect/google/start?t=" + "x" * 43, token=None)[0] == 400
    assert _call("GET", "/connect/google/start", token=None)[0] == 400
    assert _call("GET", "/connect/google/start?t=abc&card=apr_x", token=None)[0] == 400
    assert _callbacks(env)[-1]["result"] == "launch_unknown"


# ---- GET /connect/<provider>/start?card= (the tailnet identity) -----------------------------------------

def test_the_card_link_starts_for_the_owner_through_serve(env):
    rid = K.card(env["store"])
    st, _t, h = _call("GET", f"/connect/google/start?card={rid}", token=None,
                      headers={"Tailscale-User-Login": K.OWNER})
    assert st == 302 and _hdr(h, "Location")[0].startswith("https://accounts.google.com/")
    assert _hdr(h, "Set-Cookie")


@pytest.mark.parametrize("headers", [{}, {"Tailscale-User-Login": "guest@example.org"},
                                     {"Tailscale-User-Login": "stranger@example.net"}])
def test_the_card_link_refuses_anyone_but_the_owner(env, headers):
    rid = K.card(env["store"])
    st, _t, h = _call("GET", f"/connect/google/start?card={rid}", token=None, headers=headers)
    assert st == 403 and not _hdr(h, "Location")


def test_the_card_link_refuses_a_request_that_did_not_come_through_serve(env, monkeypatch):
    monkeypatch.setattr(G, "_CONNECT_LOOPBACK", ("192.0.2.1",))
    rid = K.card(env["store"])
    st, _t, _h = _call("GET", f"/connect/google/start?card={rid}", token=None,
                       headers={"Tailscale-User-Login": K.OWNER})
    assert st == 403


# ---- Funnel -------------------------------------------------------------------------------------------

def test_every_connect_route_refuses_a_funnel_request(env):
    rid = K.card(env["store"])
    st, body, _ = _start(rid)
    assert st == 200
    t_path = _path(body["launch_url"])
    owner = {"Tailscale-User-Login": K.OWNER, **FUNNEL}
    assert _call("POST", "/connect/google/start", body=json.dumps({"card": rid}), headers=FUNNEL)[0] == 404
    assert _call("GET", t_path, token=None, headers=FUNNEL)[0] == 404
    assert _call("GET", f"/connect/google/start?card={rid}", token=None, headers=owner)[0] == 404
    assert _call("GET", "/connect/google/callback?code=x&state=y", token=None, headers=FUNNEL)[0] == 404
    assert _call("GET", f"/connect/episodes/{body['episode']}", headers=FUNNEL)[0] == 404
    # the Funnel refusal burned nothing: the same launch still opens from the tailnet
    assert _call("GET", t_path, token=None)[0] == 302


# ---- GET /connect/<provider>/callback: state and cookie -------------------------------------------------

def test_an_unknown_state_is_refused(env):
    st, txt, h = _callback("z" * 43, "c" * 64)
    assert st == 400 and "not one the server started" in txt
    assert _callbacks(env)[-1]["result"] == "state_unknown"
    assert env["google"].posts == [], "no exchange for an unknown state"


def test_a_state_is_used_once(env):
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid, client="web")
    _callback(state, cookie)
    n = len(env["google"].posts)
    st, _t, _h = _callback(state, cookie)
    assert st == 400 and _callbacks(env)[-1]["result"] == "state_used"
    assert len(env["google"].posts) == n, "a used state never reaches the token endpoint again"


def test_an_expired_state_is_refused(env, monkeypatch):
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid, client="web")
    real = cs._now
    monkeypatch.setattr(cs, "_now", lambda: real() + cs.EPISODE_TTL_S + 1)
    st, _t, _h = _callback(state, cookie)
    assert st == 410 and _callbacks(env)[-1]["result"] == "expired" and env["google"].posts == []


def test_a_missing_cookie_fails_and_burns_the_state(env):
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid, client="web")
    st, _t, _h = _callback(state, None)
    assert st == 400 and _callbacks(env)[-1]["result"] == "cookie_mismatch" and env["google"].posts == []
    assert _callback(state, cookie)[0] == 400 and _callbacks(env)[-1]["result"] == "state_used"
    assert cs.get(ep_id)["status"] == "failed"


def test_a_cookie_from_another_browser_fails(env):
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid, client="web")
    rid2 = K.card(env["store"], name="GMAIL_TOKEN_B")
    _loc2, _state2, cookie2, _ = _launch(env, rid2, client="web")
    st, _t, _h = _callback(state, cookie2)
    assert st == 400 and _callbacks(env)[-1]["result"] == "cookie_mismatch" and env["google"].posts == []


def test_a_provider_error_fails(env):
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid, client="web")
    # an error beside a code (a confused or hostile redirect) is still the provider's refusal: no exchange
    st, _t, _h = _call("GET", f"/connect/google/callback?error=access_denied&code=x&state={state}", token=None,
                       headers={"Cookie": f"{cs.COOKIE_NAME}={cookie}"})
    assert st == 400 and _callbacks(env)[-1]["result"] == "provider_error" and env["google"].posts == []


def test_the_exchange_sends_the_pkce_verifier_the_code_and_the_exact_redirect(env):
    rid = K.card(env["store"])
    loc, state, cookie, ep_id = _launch(env, rid, client="web")
    verifier = cs.get(ep_id)["verifier"]
    _callback(state, cookie)
    url, form = env["google"].posts[0]
    assert url == "https://oauth2.googleapis.com/token"
    assert form["grant_type"] == "authorization_code" and form["code"] == K.SENTINEL_CODE
    assert form["code_verifier"] == verifier
    assert cs.pkce_challenge(form["code_verifier"]) == parse_qs(urlsplit(loc).query)["code_challenge"][0]
    assert form["redirect_uri"] == K.BASE + "/connect/google/callback"
    assert form["client_id"] == K.CLIENT_ID and form["client_secret"] == K.SENTINEL_SECRET


def test_a_failed_exchange_fails(env):
    env["google"].status = 400
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid, client="web")
    st, _t, _h = _callback(state, cookie)
    assert st == 400 and _callbacks(env)[-1]["result"] == "exchange_failed"


def test_the_app_gets_the_done_hop_with_no_secret(env):
    env["google"].status = 400
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid)
    st, _t, h = _callback(state, cookie)
    loc = _hdr(h, "Location")[0]
    assert st == 302 and loc == f"orchestraos://connect/done?episode={ep_id}&result=failed"
    assert any("__Host-connect=" in c and "Max-Age=0" in c for c in _hdr(h, "Set-Cookie")), "cookie cleared"


# ---- GET /connect/episodes/<id> -----------------------------------------------------------------------

def test_the_episode_status_is_read_scope_and_carries_no_secret(env):
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid)
    assert _call("GET", f"/connect/episodes/{ep_id}", token=None)[0] == 401
    st, body, _ = _call("GET", f"/connect/episodes/{ep_id}", token="read")
    assert st == 200 and body["state"] == "opened" and body["episode"] == ep_id
    assert not ({"verifier", "nonce", "state_hash", "launch_hash"} & set(body))
    assert _call("GET", "/connect/episodes/cep_nope", token="read")[0] == 404


# ---- logs ---------------------------------------------------------------------------------------------

def test_the_access_log_never_carries_the_query_of_a_connect_route(env):
    rid = K.card(env["store"])
    _loc, state, cookie, _ep = _launch(env, rid, client="web")
    _callback(state, cookie)
    msgs = [r.getMessage() for r in env["caplog"].records if r.name == "aiohttp.access"]
    assert any("/connect/google/callback?[redacted]" in m for m in msgs), "the redactor ran on a real access line"
    for r in env["caplog"].records:
        text = r.getMessage() + str(getattr(r, "first_request_line", ""))
        assert state not in text and K.SENTINEL_CODE not in text, r.name


# ---- the id_token and the grant, through the real route ----------------------------------------------

@pytest.mark.parametrize("claims,result", [
    ({"email": "intruder@example.com"}, "account_mismatch"),
    ({"hd": "example.net"}, "hd_mismatch"),
    ({"hd": None}, "hd_mismatch"),
    ({"nonce": "nonce-" + "q" * 40}, "identity_mismatch"),
    ({"aud": "another-client.apps.example.com"}, "identity_mismatch"),
    ({"iss": "https://accounts.example.net"}, "identity_mismatch"),
    ({"exp": 1000}, "identity_mismatch"),
    ({"email_verified": False}, "identity_mismatch"),
])
def test_a_token_that_fails_a_claim_check_stores_nothing(env, claims, result):
    env["google"].claims = claims
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid, client="web")
    st, _t, _h = _callback(state, cookie)
    assert st == 400 and _callbacks(env)[-1]["result"] == result
    assert cs.get(ep_id)["status"] == "failed" and cs.get(ep_id)["reason"] == result
    assert not (env["root"] / K.SEAT / K.TOKEN_NAME).exists()
    assert env["store"].get(rid)["status"] == "pending"


def test_a_token_signed_by_another_key_stores_nothing(env):
    K.rsa_key("kid-other")
    env["google"].sign_kid = "kid-other"
    rid = K.card(env["store"])
    _loc, state, cookie, _ep = _launch(env, rid, client="web")
    _callback(state, cookie)
    assert _callbacks(env)[-1]["result"] == "identity_mismatch"
    assert not (env["root"] / K.SEAT / K.TOKEN_NAME).exists()


def test_a_narrowed_grant_fails_rather_than_narrows(env):
    env["google"].scope = "openid https://www.googleapis.com/auth/userinfo.email"
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid, client="web")
    st, _t, _h = _callback(state, cookie)
    assert st == 400 and _callbacks(env)[-1]["result"] == "scope_narrowed"
    assert not (env["root"] / K.SEAT / K.TOKEN_NAME).exists()


# ---- the store, the card and the resume ---------------------------------------------------------------

import stat  # noqa: E402
import secret_store as ss  # noqa: E402


def _connected(env, client="app"):
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid, client=client)
    st, txt, h = _callback(state, cookie)
    return rid, ep_id, st, txt, h


def test_a_good_callback_stores_the_refresh_token_by_reference_and_answers_the_card(env):
    rid, ep_id, st, _t, h = _connected(env)
    assert st == 302 and _hdr(h, "Location")[0] == f"orchestraos://connect/done?episode={ep_id}&result=ok"
    f = env["root"] / K.SEAT / K.TOKEN_NAME
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    value = json.loads(f.read_text())
    assert value["refresh_token"] == K.SENTINEL_REFRESH and value["account"] == K.ACCOUNT and value["hd"] == K.HD
    assert value["client_ref"] == {"seat": K.CLIENT_SEAT, "name": K.CLIENT_NAME}
    assert value["scopes"] == ["gmail.readonly"] and value["provider"] == "google"
    row = env["store"].get(rid)
    assert row["status"] == "answered" and row["answer"] == "connected"
    assert f"connect_token.py {K.TOKEN_NAME}" in row["answer_text"] and "r•••@example.com" in row["answer_text"]
    stored = [a for a in _audit(env) if a["event"] == "stored"][-1]
    assert stored["kind"] == "oauth_refresh" and stored["surface"] == "connect" and stored["card_id"] == rid
    assert _callbacks(env)[-1]["result"] == "ok"
    assert env["resumed"] == [rid]
    st, body, _ = _call("GET", f"/connect/episodes/{ep_id}", token="read")
    assert body["state"] == "ok" and body["account_masked"] == "r•••@example.com"


def test_a_browser_gets_a_page_and_the_web_a_post_to_its_own_origin_only(env, monkeypatch):
    _rid, _ep, st, txt, _h = _connected(env, client="web")
    assert st == 200 and "Google connected" in txt and "postMessage" not in txt
    monkeypatch.setenv("ORCHESTRA_CONNECT_DASHBOARD_ORIGIN", "https://dash.example.org")
    rid = K.card(env["store"], name="GMAIL_TOKEN_B")
    _loc, state, cookie, _ = _launch(env, rid, client="web")
    st, txt, h = _callback(state, cookie)
    assert '"https://dash.example.org"' in txt and "'*'" not in txt and '"*"' not in txt
    csp = _hdr(h, "Content-Security-Policy")[0]
    assert "script-src 'nonce-" in csp and "default-src 'none'" in csp


def test_the_refresh_token_is_never_read_raw(env, capsys, monkeypatch):
    _connected(env)
    with pytest.raises(ss.SecretError) as e:
        ss.read(K.SEAT, K.TOKEN_NAME)
    assert e.value.code == "oauth_refresh_refused"
    import secret_read
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert secret_read.main([K.TOKEN_NAME, "--seat", K.SEAT]) == 2
    out = capsys.readouterr()
    assert K.SENTINEL_REFRESH not in out.out + out.err and "connect_token.py" in out.err


def test_a_card_connects_once(env):
    rid = K.card(env["store"])
    loc, state, cookie, ep1 = _launch(env, rid, client="web")
    loc2, state2, cookie2, ep2 = _launch(env, rid, client="web")        # a second tap before the first finished
    env["google"].pending_nonce = env["google"].nonce_of(loc)
    assert _callback(state, cookie)[0] == 200
    env["google"].pending_nonce = env["google"].nonce_of(loc2)
    fp = [a for a in _audit(env) if a["event"] == "stored"][-1]["fp"]
    st, txt, _h = _callback(state2, cookie2)
    assert st == 400 and _callbacks(env)[-1]["result"] == "already_connected"
    assert [a["fp"] for a in _audit(env) if a["event"] == "stored"] == [fp], "one store, no second value"
    assert not (env["root"] / K.SEAT / f"{K.TOKEN_NAME}.prev").exists()
    st, body, _ = _start(rid)
    assert st == 409 and body["error"] == "already_connected"


def test_a_tap_never_answers_a_connect_card(env):
    rid = K.card(env["store"])
    assert env["store"].record_answer(rid, "approve", "ok") is False
    st, body, _ = _call("POST", "/approval-answers", body=json.dumps({"id": rid, "answer": "approve"}))
    assert st == 423 and env["store"].get(rid)["status"] == "pending"


def test_a_store_that_cannot_answer_the_card_rolls_the_file_back(env, monkeypatch):
    from approval_schema import ApprovalStore
    monkeypatch.setattr(ApprovalStore, "record_answer", lambda self, *a, **k: False)
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid, client="web")
    st, _t, _h = _callback(state, cookie)
    assert st == 400 and _callbacks(env)[-1]["result"] == "card_closed"
    assert not (env["root"] / K.SEAT / K.TOKEN_NAME).exists()
    assert [a for a in _audit(env) if a["event"] == "rolled_back"]
    assert env["resumed"] == []


def test_a_grant_without_a_refresh_token_stores_nothing(env):
    env["google"].refresh = None
    rid = K.card(env["store"])
    _loc, state, cookie, _ep = _launch(env, rid, client="web")
    assert _callback(state, cookie)[0] == 400 and _callbacks(env)[-1]["result"] == "exchange_failed"
    assert env["store"].get(rid)["status"] == "pending"


def test_no_secret_reaches_a_log_stdout_a_response_the_db_or_the_audit(env, capfd):
    """SENTINEL: the client secret, the code, the refresh and access tokens, and the episode's state, verifier and
    nonce appear nowhere but in the files that must hold them (the token file and the client files)."""
    rid = K.card(env["store"])
    st, body, _ = _start(rid, client="web")
    st2, txt2, h2 = _call("GET", _path(body["launch_url"]), token=None)
    loc = _hdr(h2, "Location")[0]
    state = parse_qs(urlsplit(loc).query)["state"][0]
    cookie = _hdr(h2, "Set-Cookie")[0].split(";", 1)[0].split("=", 1)[1]
    env["google"].pending_nonce = env["google"].nonce_of(loc)
    ep = cs.get(body["episode"])
    verifier, nonce = ep["verifier"], ep["nonce"]
    st3, txt3, h3 = _callback(state, cookie)
    st4, body4, _ = _call("GET", f"/connect/episodes/{body['episode']}", token="read")
    assert st3 == 200 and body4["state"] == "ok"
    needles = list(K.secret_values()) + [state, verifier, nonce]
    hits = []
    for r in env["caplog"].records:
        text = r.getMessage() + str(getattr(r, "first_request_line", ""))
        hits += [f"log:{r.name}" for n in needles if n in text]
    out = capfd.readouterr()
    hits += ["stdout/stderr" for n in needles if n in out.out + out.err]
    for resp in (body, txt3, body4, json.dumps(h3)):
        hits += ["response" for n in needles if n in (resp if isinstance(resp, str) else json.dumps(resp))]
    con = sqlite3.connect(env["db"])
    for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        for row in con.execute(f"SELECT * FROM {t}"):
            hits += [f"db:{t}" for n in needles if any(n in str(v) for v in row)]
    audit = (env["root"] / "audit.jsonl").read_text()
    hits += ["audit" for n in needles if n in audit]
    for p in (env["root"] / ".connect").glob("cep_*.json"):
        hits += [f"episode:{p.name}" for n in needles if n in p.read_text()]
    assert hits == [], f"a secret leaked into {sorted(set(hits))}"
    assert K.SENTINEL_REFRESH in (env["root"] / K.SEAT / K.TOKEN_NAME).read_text(), "positive control"


# ---- the card is looked at again right before the store (review r1 finding 5) --------------------------

def _revoked_tokens(env):
    return [f["token"] for u, f in env["google"].posts if u.endswith("/revoke")]


def test_a_card_withdrawn_during_the_sign_in_stores_nothing(env):
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid, client="web")
    ok, _why = env["store"].retire(rid, K.SEAT, "no longer needed")
    assert ok
    st, _t, _h = _callback(state, cookie)
    assert st == 400 and _callbacks(env)[-1]["result"] == "card_closed"
    assert not (env["root"] / K.SEAT / K.TOKEN_NAME).exists()
    assert _revoked_tokens(env) == [], "never revoked: Google would end the whole grant for this account"


def test_a_card_that_expired_during_the_sign_in_stores_nothing(env):
    rid = K.card(env["store"])
    _loc, state, cookie, ep_id = _launch(env, rid, client="web")
    con = sqlite3.connect(env["db"])
    menu = json.loads(con.execute("SELECT menu FROM approval_requests WHERE id=?", [rid]).fetchone()[0])
    menu["connect"]["expires_at"] = "2020-01-01T00:00:00+00:00"
    con.execute("UPDATE approval_requests SET menu=? WHERE id=?", [json.dumps(menu), rid])
    con.commit()
    con.close()
    st, _t, _h = _callback(state, cookie)
    assert st == 400 and _callbacks(env)[-1]["result"] == "card_closed"
    assert not (env["root"] / K.SEAT / K.TOKEN_NAME).exists() and _revoked_tokens(env) == []


def test_the_losing_episode_of_a_connected_card_leaves_the_winners_token_alone(env):
    rid = K.card(env["store"])
    loc, state, cookie, _ = _launch(env, rid, client="web")
    loc2, state2, cookie2, _ = _launch(env, rid, client="web")
    env["google"].pending_nonce = env["google"].nonce_of(loc)
    assert _callback(state, cookie)[0] == 200
    env["google"].pending_nonce = env["google"].nonce_of(loc2)
    assert _callback(state2, cookie2)[0] == 400
    assert _callbacks(env)[-1]["result"] == "already_connected"
    assert _revoked_tokens(env) == [], "revoking the loser would end the winner's grant too"
    assert json.loads((env["root"] / K.SEAT / K.TOKEN_NAME).read_text())["refresh_token"] == K.SENTINEL_REFRESH


# ---- bounded work on the unauthenticated routes (review r1 finding 6) ----------------------------------

def test_the_public_routes_are_rate_limited_before_any_store_work(env, monkeypatch):
    monkeypatch.setattr(G, "CONNECT_RATE_PER_MIN", 2)
    calls = []
    monkeypatch.setattr(cf, "launch", lambda *a: calls.append("launch") or cf.page(400, "x", "y"))
    monkeypatch.setattr(cf, "callback", lambda *a: calls.append("callback") or cf.page(400, "x", "y"))
    for _ in range(2):
        assert _call("GET", "/connect/google/start?t=" + "x" * 43, token=None)[0] == 400
        assert _call("GET", "/connect/google/callback?code=x&state=y", token=None)[0] == 400
    assert _call("GET", "/connect/google/start?t=" + "x" * 43, token=None)[0] == 429
    assert _call("GET", "/connect/google/callback?code=x&state=y", token=None)[0] == 429
    assert calls == ["launch", "callback", "launch", "callback"], "a refused request did no work"


def test_one_peer_at_the_limit_does_not_lock_the_owner_out(env, monkeypatch):
    monkeypatch.setattr(G, "CONNECT_RATE_PER_MIN", 2)
    monkeypatch.setattr(cf, "launch", lambda *a: cf.page(400, "x", "y"))
    monkeypatch.setattr(cf, "callback", lambda *a: cf.page(400, "x", "y"))
    peer, owner = {"Tailscale-User-Login": "stranger@example.net"}, {"Tailscale-User-Login": K.OWNER}
    for _ in range(3):
        _call("GET", "/connect/google/start?t=" + "x" * 43, token=None, headers=peer)
        _call("GET", "/connect/google/callback?code=x&state=y", token=None, headers=peer)
    assert _call("GET", "/connect/google/start?t=" + "x" * 43, token=None, headers=peer)[0] == 429
    assert _call("GET", "/connect/google/start?t=" + "x" * 43, token=None, headers=owner)[0] == 400
    assert _call("GET", "/connect/google/callback?code=x&state=y", token=None, headers=owner)[0] == 400


def test_the_rate_buckets_stay_bounded(env, monkeypatch):
    monkeypatch.setattr(G, "CONNECT_RATE_KEYS", 4)
    monkeypatch.setattr(cf, "launch", lambda *a: cf.page(400, "x", "y"))
    for i in range(10):
        _call("GET", "/connect/google/start?t=" + "x" * 43, token=None,
              headers={"Tailscale-User-Login": f"peer{i}@example.net"})
    assert len(G._connect_rate) <= 4


def test_a_direct_caller_cannot_claim_a_login_for_the_rate_limit(env, monkeypatch):
    """review r3 low: off loopback (gateway host 0.0.0.0) the login header is the client's own: key by address."""
    from types import SimpleNamespace as NS
    monkeypatch.setattr(G, "CONNECT_RATE_PER_MIN", 2)

    def req(remote, login):
        return NS(remote=remote, headers={"Tailscale-User-Login": login})
    for i in range(5):                                     # a new forged login per request, one address
        G._connect_rate_ok("start", req("100.64.0.9", f"fake{i}@example.net"))
    assert not G._connect_rate_ok("start", req("100.64.0.9", "another@example.net")), "one bucket per address"
    for _ in range(3):                                     # forging the owner's login does not spend the owner's bucket
        G._connect_rate_ok("start", req("100.64.0.9", K.OWNER))
    assert G._connect_rate_ok("start", req("127.0.0.1", K.OWNER))


def test_a_lookup_never_scans_the_episodes(env, monkeypatch):
    rid = K.card(env["store"])
    st, body, _ = _start(rid, client="web")

    def boom():
        raise AssertionError("an unauthenticated lookup scanned the episode dir")
    monkeypatch.setattr(cs, "_episodes", boom)
    st2, _t, h = _call("GET", _path(body["launch_url"]), token=None)
    assert st2 == 302
    loc = _hdr(h, "Location")[0]
    env["google"].pending_nonce = env["google"].nonce_of(loc)
    state = parse_qs(urlsplit(loc).query)["state"][0]
    cookie = _hdr(h, "Set-Cookie")[0].split(";", 1)[0].split("=", 1)[1]
    assert _call("GET", "/connect/google/callback?code=x&state=" + "q" * 43, token=None)[0] == 400
    assert _callback(state, cookie)[0] == 200, "the whole good callback ran without a scan"


def test_store_connected_itself_refuses_a_card_that_is_not_pending(env):
    """Defence in depth under the callback's own re-check: the store never answers a closed card."""
    import secret_store as ss
    rid = K.card(env["store"])
    env["store"].retire(rid, K.SEAT, "no longer needed")
    with pytest.raises(ss.SecretError) as e:
        ss.store_connected(rid, json.dumps({"refresh_token": K.SENTINEL_REFRESH}), store=env["store"], resume=False)
    assert e.value.code == "not_pending" and not (env["root"] / K.SEAT / K.TOKEN_NAME).exists()
    # refused BEFORE anything is written: no stored line and no rollback (record_answer's own answer-once guard
    # would also roll a write back, but the value must never touch the disk at all)
    assert not [a for a in _audit(env) if a.get("card_id") == rid and a["event"] in ("stored", "rolled_back")]
