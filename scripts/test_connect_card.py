"""One-button Connect: the `connect` card (scripts/connect_card.py, connect_request.py), its link kind
(scripts/card_link.py) and the gateway's capability gate (watch_gateway._connect_row).

Fenced with connect_testkit (scratch data dir, HOME and approvals db; nothing can push or reach the network).
"""
import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import card_link  # noqa: E402
import connect_card as cc  # noqa: E402
import connect_request  # noqa: E402
import connect_testkit as K  # noqa: E402
import scripts.watch_gateway as G  # noqa: E402
import secret_store as ss  # noqa: E402

PHONE = {"id": "dev-phone", "label": "phone", "scopes": ["read", "approve"]}
CAN = {"X-Client-Capabilities": "hydrates-multipart, secret_form, connect"}


@pytest.fixture
def env(monkeypatch, tmp_path, caplog):
    e = K.fenced(monkeypatch, tmp_path)
    monkeypatch.setattr(G, "resolve_principal",
                        lambda request: PHONE if request.headers.get("Authorization") == "Bearer phone" else None)
    monkeypatch.setattr(G, "_perm_pseudo_rows", lambda: [])
    caplog.set_level(logging.DEBUG)
    return e


def _req(env, **kw):
    args = dict(seat=K.SEAT, provider="google", name=K.TOKEN_NAME, scopes=["gmail.readonly"], account=K.ACCOUNT,
                hd=K.HD, client=K.CLIENT_NAME, store=env["store"])
    args.update(kw)
    return cc.request(**args)


def _get(path, headers=None):
    async def go():
        async with TestClient(TestServer(G.build_app()), cookie_jar=aiohttp.DummyCookieJar()) as c:
            r = await c.get(path, headers={"Authorization": "Bearer phone", **(headers or {})})
            return r.status, json.loads(await r.read())
    return asyncio.run(go())


# ---- the card -----------------------------------------------------------------------------------------

def test_a_request_is_a_connect_card_with_its_spec_and_a_connect_link(env):
    rid = _req(env)
    row = env["store"].get(rid)
    assert row["kind"] == "connect" and row["status"] == "pending" and row["from_agent"] == K.SEAT
    spec = cc.spec_of(row)
    assert spec["provider"] == "google" and spec["name"] == K.TOKEN_NAME and spec["account"] == K.ACCOUNT
    assert spec["hd"] == K.HD and spec["client"] == K.CLIENT_NAME and spec["scopes_words"] == "read your Gmail"
    link = json.loads(row["evidence"])["link"]
    assert link == {"url": f"{K.BASE}/connect/google/start?card={rid}", "label": "Connect Google",
                    "kind": "connect", "provider": "google"}
    assert "r•••@example.com" in row["summary"] and K.ACCOUNT not in row["summary"]


def test_asking_again_gives_the_open_card_and_a_changed_ask_replaces_it(env):
    rid = _req(env)
    assert _req(env) == rid
    rid2 = _req(env, account="other@example.com")
    assert rid2 != rid and env["store"].get(rid)["status"] != "pending"


@pytest.mark.parametrize("kw,code", [
    (dict(provider="github"), "unknown_provider"), (dict(scopes=["gmail.modify"]), "bad_scopes"),
    (dict(scopes=[]), "bad_scopes"), (dict(account="not-an-email"), "bad_account"),
    (dict(hd="bad domain"), "bad_hd"), (dict(client="lower"), "bad_client"), (dict(name="lower"), "bad_name"),
    (dict(seat="../x"), "bad_seat")])
def test_a_bad_request_is_refused(env, kw, code):
    with pytest.raises(cc.CardError) as e:
        _req(env, **kw)
    assert e.value.code == code


def test_no_card_without_a_base_url(env, monkeypatch):
    monkeypatch.delenv("ORCHESTRA_CONNECT_BASE_URL")
    with pytest.raises(cc.CardError) as e:
        _req(env)
    assert e.value.code == "not_configured"


def test_a_hand_written_spec_that_fails_a_check_is_no_connect_card(env):
    rid = K.card(env["store"], seat="seat-b")
    row = env["store"].get(rid)
    assert cc.spec_of(row) is not None
    row = dict(row, from_agent="seat-c")
    assert cc.spec_of(row) is None, "the spec's seat must be the card's author"


def test_an_expired_card_is_swept(env):
    rid = _req(env)
    later = datetime.now(timezone.utc) + cc.CARD_TTL + timedelta(minutes=1)
    assert rid in ss.sweep(store=env["store"], now=later)["retired"]


# ---- the CLI ------------------------------------------------------------------------------------------

def test_the_cli_files_the_card_and_prints_its_id(env, capsys):
    rc = connect_request.main(["--from", K.SEAT, "--provider", "google", "--name", K.TOKEN_NAME, "--scopes",
                               "gmail.readonly", "--account", K.ACCOUNT, "--hd", K.HD, "--client", K.CLIENT_NAME])
    out = capsys.readouterr().out.strip()
    assert rc == 0 and env["store"].get(out)["kind"] == "connect"


def test_the_cli_needs_a_domain_or_consumer(env):
    with pytest.raises(SystemExit):
        connect_request.main(["--from", K.SEAT, "--provider", "google", "--name", K.TOKEN_NAME, "--scopes",
                              "gmail.readonly", "--account", K.ACCOUNT])


def test_the_cli_consumer_card_has_no_domain(env, capsys):
    assert connect_request.main(["--from", K.SEAT, "--provider", "google", "--name", K.TOKEN_NAME, "--scopes",
                                 "gmail.readonly", "--account", K.ACCOUNT, "--consumer", "--client",
                                 K.CLIENT_NAME]) == 0
    assert cc.spec_of(env["store"].get(capsys.readouterr().out.strip()))["hd"] is None


def test_the_cli_is_authorship_guarded(env, monkeypatch):
    import approval
    monkeypatch.setattr(approval, "_authorship_guard", lambda seat, advice=True: False)
    assert connect_request.main(["--from", "seat-other", "--provider", "google", "--name", K.TOKEN_NAME,
                                 "--scopes", "gmail.readonly", "--account", K.ACCOUNT, "--hd", K.HD]) == 4


def test_the_cli_refuses_a_bad_ask(env, capsys):
    assert connect_request.main(["--from", K.SEAT, "--provider", "google", "--name", K.TOKEN_NAME, "--scopes",
                                 "gmail.modify", "--account", K.ACCOUNT, "--hd", K.HD]) == 2
    assert "REFUSED: bad_scopes" in capsys.readouterr().err


# ---- link kinds ---------------------------------------------------------------------------------------

def test_link_kinds_are_checked_on_write_and_dropped_on_serve():
    u = "https://gateway.example.org/connect/google/start?card=apr_x"
    assert card_link.validate(u, "Connect", kind="connect", provider="google")["kind"] == "connect"
    for kw in (dict(kind="popup"), dict(kind="connect"), dict(provider="google"), dict(kind="web", signin="yes")):
        with pytest.raises(card_link.LinkError):
            card_link.validate(u, "Connect", **kw)
    assert card_link.served({"url": u, "label": "x", "kind": "popup", "provider": "google"}) == \
        {"url": u, "label": "x"}
    assert card_link.served({"url": u, "label": "x", "kind": "web", "signin": True}) == \
        {"url": u, "label": "x", "kind": "web", "signin": True}
    assert card_link.served({"url": u, "label": "x"}) == {"url": u, "label": "x"}, "a plain link is unchanged"


# ---- the capability gate ------------------------------------------------------------------------------

def _pending_row(rid, headers=None):
    st, body = _get("/pending-approvals", headers)
    assert st == 200
    return next(r for r in body["pending"] if r["id"] == rid)


def test_a_connect_capable_client_gets_menu_connect_and_the_connect_link(env):
    rid = _req(env)
    r = _pending_row(rid, CAN)
    assert r["menu"] == {"connect": {"provider": "google", "name": K.TOKEN_NAME, "scopes_words": "read your Gmail",
                                     "seat": K.SEAT, "expires_at": cc.spec_of(env["store"].get(rid))["expires_at"],
                                     "account_masked": "r\u2022\u2022\u2022@example.com"},
                         "options": []}
    assert r["link"]["kind"] == "connect" and r["link"]["provider"] == "google" and r["options"] == []
    assert K.ACCOUNT not in json.dumps(r) and K.CLIENT_NAME not in json.dumps(r)


@pytest.mark.parametrize("headers", [None, {"X-Client-Capabilities": "hydrates-multipart, secret_form"},
                                     {"X-Client-Capabilities": ""}])
def test_any_other_client_gets_a_read_only_notice_with_the_plain_link(env, headers):
    rid = _req(env)
    r = _pending_row(rid, headers)
    assert r["menu"]["read_only"] is True and r["options"] == [] and "connect" not in r["menu"]
    assert r["link"] == {"url": f"{K.BASE}/connect/google/start?card={rid}", "label": "Connect Google"}
    assert K.ACCOUNT not in json.dumps(r) and K.CLIENT_NAME not in json.dumps(r)


def test_the_detail_route_serves_through_the_same_gate(env):
    rid = _req(env)
    st, body = _get(f"/approvals/{rid}", CAN)
    assert st == 200 and "connect" in body["approval"]["menu"]
    st, body = _get(f"/approvals/{rid}")
    assert body["approval"]["menu"]["read_only"] is True and "kind" not in body["approval"]["link"]
    assert K.ACCOUNT not in json.dumps(body) and K.CLIENT_NAME not in json.dumps(body)


def test_capabilities_advertise_connect(env):
    st, body = _get("/gateway/capabilities")
    assert st == 200 and "connect" in body["features"]


# ---- the web feed (approval.py pending --json -> the API) ---------------------------------------------

def test_the_web_feed_never_carries_the_raw_spec(env, capsys):
    import approval
    rid = _req(env)
    row = approval._feed_row(env["store"].get(rid))
    assert row["kind"] == "connect" and row["options"] == []
    assert row["menu"] == {"connect": cc.served(cc.spec_of(env["store"].get(rid))), "options": []}
    assert row["menu"]["connect"]["account_masked"] == "r\u2022\u2022\u2022@example.com"
    assert row["link"]["kind"] == "connect", "the API decides: it strips the kind for a client without the capability"
    assert approval.main(["pending", "--json"]) in (0, None)
    feed = json.loads(capsys.readouterr().out)
    items = feed if isinstance(feed, list) else feed.get("pending", feed.get("items", []))
    got = [x for x in items if x.get("id") == rid]
    assert got and got[0]["options"] == [] and "connect" in got[0]["menu"]
    for text in (json.dumps(row), json.dumps(got)):
        assert K.ACCOUNT not in text and K.CLIENT_NAME not in text and '"hd"' not in text


def test_a_hand_written_connect_row_is_a_read_only_notice_on_the_feed(env):
    import approval
    rid = _req(env, seat="seat-b")                   # a real card, with its link in evidence
    row = dict(env["store"].get(rid), from_agent="seat-c")
    assert approval._feed_row(env["store"].get(rid))["link"] is not None
    out = approval._feed_row(row)
    assert out["menu"]["read_only"] is True and out["link"] is None and out["options"] == []
