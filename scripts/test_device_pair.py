"""Pair the owner's phone as an ADMIN device from the web panel (scripts/device_pair.py, gm msg_3b38a0a9).

The code mints nothing until the phone redeems it; only a person makes one; one live phone; the code and the token
never reach the audit file; the device list carries no token material; revoke is the person's act too."""
import asyncio
import importlib.util
import json
import pathlib
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

from scripts import device_pair as DP  # noqa: E402
from scripts.device_tokens import DeviceStore, LEGACY_LABEL  # noqa: E402
from scripts.pairing import PairingStore, parse_pair_input  # noqa: E402

BASE = "https://gw.example:8890"


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path))
    monkeypatch.setenv("ORCHESTRA_PUBLIC_URL", BASE)
    monkeypatch.setattr(DP, "_person_refusal", lambda caller: None)       # a person, unless a test says otherwise
    return tmp_path


def code_of(out):
    return parse_pair_input(out["pair_token"])["code"]


def phones(lab):
    return [d for d in DeviceStore(lab / "state" / "devices").list() if d["label"] == DP.ADMIN_PHONE_LABEL]


def audit_text(lab):
    p = lab / "state" / "audit" / "device-pairing.jsonl"
    return p.read_text() if p.exists() else ""


def test_a_person_gets_a_code_that_mints_nothing_until_redeemed(lab):
    out = DP.admin_code("owner@example.com")
    assert out["status"] == 200 and out["pair_token"].startswith("orc1_"), out
    assert out["scopes"] == ["read", "approve", "message", "admin"] and out["label"] == DP.ADMIN_PHONE_LABEL
    assert phones(lab) == [], "no device exists while the code waits"
    files = list((lab / "state" / "pairing").glob("*.json"))
    assert len(files) == 1 and "token" not in json.loads(files[0].read_text()), "the code file holds no token"
    assert oct(files[0].stat().st_mode & 0o777) == "0o600"
    got = DP.pairing().redeem(code_of(out))
    token, why = DP.redeem_mint(got)
    assert token and why is None
    rec = DeviceStore(lab / "state" / "devices").resolve(token)
    assert rec["label"] == DP.ADMIN_PHONE_LABEL and rec["scopes"] == ["read", "approve", "message", "admin"]
    assert rec["minted_by"] == DP.MINTED_BY
    assert DP.pairing().redeem(code_of(out)) is None, "single use"


def test_an_agent_or_unknown_caller_is_refused_and_nothing_is_made(lab, monkeypatch):
    for who in ("agent:some-seat", "agent_runtime:claude", "caller_unknown:peer"):
        monkeypatch.setattr(DP, "_person_refusal", lambda caller, w=who: w)
        out = DP.admin_code("owner@example.com")
        assert out["status"] == 403 and out["why"] == who, out
    assert not (lab / "state" / "pairing").exists() or not list((lab / "state" / "pairing").glob("*.json"))
    assert phones(lab) == []
    assert '"kind": "refused"' in audit_text(lab)


def test_one_live_phone_and_one_open_code(lab):
    first = DP.admin_code("owner@example.com")
    again = DP.admin_code("owner@example.com")
    assert again["status"] == 409 and "still open" in again["error"], "a second code while one is open"
    DP.redeem_mint(DP.pairing().redeem(code_of(first)))
    third = DP.admin_code("owner@example.com")
    assert third["status"] == 409 and "Revoke it first" in third["error"], "a second phone while one is live"
    assert len(phones(lab)) == 1


def test_a_code_redeemed_after_another_phone_was_paired_mints_nothing(lab):
    out = DP.admin_code("owner@example.com")
    DeviceStore(lab / "state" / "devices").mint(DP.ADMIN_PHONE_LABEL, ["read", "admin"], minted_by="cli")
    token, why = DP.redeem_mint(DP.pairing().redeem(code_of(out)))
    assert token is None and "Revoke it first" in why
    assert len(phones(lab)) == 1


def test_an_expired_code_mints_nothing(lab, monkeypatch):
    out = DP.admin_code("owner@example.com")
    store = DP.pairing()
    monkeypatch.setattr(store, "_now", lambda: time.time() + DP.TTL_S + 5)
    assert store.redeem(code_of(out)) is None
    assert phones(lab) == []


def test_only_the_shape_this_module_makes_is_minted(lab):
    good = {"label": DP.ADMIN_PHONE_LABEL, "scopes": list(DP.ADMIN_PHONE_SCOPES), "minted_by": DP.MINTED_BY}
    for bad in ({**good, "scopes": ["*"]}, {**good, "scopes": ["read", "admin", "inject"]}, {**good, "label": "x"},
                {**good, "minted_by": "someone"}, {**good, "scopes": 5}, {**good, "scopes": "read,approve,message,admin"},
                {**good, "scopes": None}, None, "x"):
        assert DP.redeem_mint({"base_url": BASE, "mint": bad}) == (None, "pairing failed"), bad
    assert phones(lab) == []


def test_the_code_and_the_token_never_reach_the_audit_file(lab):
    out = DP.admin_code("owner@example.com")
    token, _ = DP.redeem_mint(DP.pairing().redeem(code_of(out)))
    text = audit_text(lab)
    assert code_of(out) not in text and out["pair_token"] not in text and token not in text
    kinds = [json.loads(line)["kind"] for line in text.splitlines()]
    assert kinds == ["code", "redeem"], kinds


def test_the_list_carries_no_token_material_and_revoke_is_the_persons(lab, monkeypatch):
    store = DeviceStore(lab / "state" / "devices")
    did, token = store.mint("tablet", ["read"])
    legacy, _ = store.mint(LEGACY_LABEL, ["*"])
    listed = DP.list_devices()
    assert listed["status"] == 200 and {d["id"] for d in listed["devices"]} == {did, legacy}
    assert token not in json.dumps(listed) and "token_sha256" not in json.dumps(listed)
    monkeypatch.setattr(DP, "_person_refusal", lambda caller: "agent:some-seat")
    assert DP.revoke(did, "owner@example.com")["status"] == 403
    assert store.resolve(token) is not None
    monkeypatch.setattr(DP, "_person_refusal", lambda caller: None)
    assert DP.revoke(legacy, "owner@example.com")["status"] == 403, "the fleet key is rotated, not revoked here"
    assert DP.revoke("0123456789abcdef", "owner@example.com")["status"] == 404
    assert DP.revoke(did, "owner@example.com") == {"ok": True, "status": 200, "id": did, "revoked": True}
    assert store.resolve(token) is None
    assert DP.revoke(did, "owner@example.com")["status"] == 409


def test_the_cli_prints_one_json_verdict(lab, capsys):
    rc = DP.main(["admin-code", "--login=owner@example.com", "--peer", "unknown"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["status"] == 200 and out["pair_token"].startswith("orc1_")


# ---------------------------------------------------------------- the gateway's /pair/exchange


def _gateway():
    spec = importlib.util.spec_from_file_location("watch_gateway", ROOT / "scripts" / "watch_gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _PostReq:
    def __init__(self, payload):
        self.headers, self.match_info, self.query = {}, {}, {}
        self._payload = payload

    async def json(self):
        return self._payload


def test_the_exchange_mints_the_phone_and_refuses_a_second(lab, monkeypatch):
    gw = _gateway()
    monkeypatch.setattr(gw, "_pairing_store", DP.pairing, raising=False)
    monkeypatch.setattr(gw, "_device_store", lambda: DeviceStore(lab / "state" / "devices"), raising=False)
    out = DP.admin_code("owner@example.com")
    r = asyncio.run(gw.handle_pair_exchange(_PostReq({"code": out["pair_token"]})))
    body = json.loads(r.body.decode())
    assert r.status == 200 and body["ok"] and body["base_url"] == BASE, body
    assert DeviceStore(lab / "state" / "devices").resolve(body["token"])["scopes"] == list(DP.ADMIN_PHONE_SCOPES)
    # a code made before the phone redeemed, redeemed after: refused, nothing minted
    store = DP.pairing()
    code, _ = store.mint_deferred(BASE, DP.ADMIN_PHONE_LABEL, DP.ADMIN_PHONE_SCOPES, DP.MINTED_BY)
    r2 = asyncio.run(gw.handle_pair_exchange(_PostReq({"code": code})))
    assert r2.status == 409 and "Revoke it first" in json.loads(r2.body.decode())["error"]
    assert len(phones(lab)) == 1


def test_an_old_style_code_still_hands_back_its_token(lab, monkeypatch):
    gw = _gateway()
    store = PairingStore(lab / "state" / "pairing")
    monkeypatch.setattr(gw, "_pairing_store", lambda: store, raising=False)
    code = store.mint(base_url=BASE, token="test-token")
    r = asyncio.run(gw.handle_pair_exchange(_PostReq({"code": code})))
    assert r.status == 200 and json.loads(r.body.decode()) == {"ok": True, "base_url": BASE, "token": "test-token"}


def test_ten_bad_codes_from_one_client_then_429_and_a_wrong_code_never_mints(lab, monkeypatch):
    gw = _gateway()
    monkeypatch.setattr(gw, "_pairing_store", DP.pairing, raising=False)
    monkeypatch.setattr(gw, "_pair_failures", {}, raising=False)
    out = DP.admin_code("owner@example.com")
    for i in range(gw.PAIR_FAIL_LIMIT):
        r = asyncio.run(gw.handle_pair_exchange(_PostReq({"code": f"wrong-{i}"})))
        assert r.status == 400
    assert phones(lab) == [], "no wrong code minted anything"
    r = asyncio.run(gw.handle_pair_exchange(_PostReq({"code": out["pair_token"]})))
    assert r.status == 429, "even the right code waits out the window"
    assert phones(lab) == []
    monkeypatch.setattr(gw, "_pair_failures", {"someone-else": [time.time()] * 3}, raising=False)
    r = asyncio.run(gw.handle_pair_exchange(_PostReq({"code": out["pair_token"]})))
    assert r.status == 200, "another client (or the window passing) is not limited"


def test_the_client_is_the_forwarded_address_only_behind_a_loopback_proxy(lab):
    gw = _gateway()

    class _T:
        def __init__(self, ip):
            self.ip = ip

        def get_extra_info(self, k):
            return (self.ip, 5555) if k == "peername" else None

    req = _PostReq({})
    req.headers = {"X-Forwarded-For": "1.1.1.1, 100.64.0.9"}
    req.transport = _T("127.0.0.1")
    assert gw._pair_client(req) == "100.64.0.9"
    req.transport = _T("100.64.0.7")
    assert gw._pair_client(req) == "100.64.0.7", "a direct caller cannot pick its own key with a header"
    for ip in ("::1", "::ffff:127.0.0.1"):
        req.transport = _T(ip)
        assert gw._pair_client(req) == "100.64.0.9", f"{ip} is loopback too"
    req.headers = {}
    req.transport = _T("127.0.0.1")
    assert gw._pair_client(req) == "127.0.0.1", "a loopback caller with no header is keyed as itself"
    req.transport = _T("::ffff:100.64.0.7")
    assert gw._pair_client(req) == "100.64.0.7", "an IPv4-mapped peer is its IPv4"
    req.transport = _T("2001:db8:1:2:aaaa::1")
    a = gw._pair_client(req)
    req.transport = _T("2001:db8:1:2:bbbb::9")
    assert gw._pair_client(req) == a == "2001:db8:1:2::/64", "one /64 is one client"
    req.transport = _T("2001:db8:1:3::1")
    assert gw._pair_client(req) != a
    req.headers = {"X-Forwarded-For": "2001:db8:9:9::5"}
    req.transport = _T("127.0.0.1")
    assert gw._pair_client(req) == "2001:db8:9:9::/64"


def test_a_flood_of_clients_never_resets_a_live_counter(lab, monkeypatch):
    gw = _gateway()
    now = time.time()
    stale = {f"10.0.{i // 250}.{i % 250}": [now - gw.PAIR_FAIL_WINDOW_S - 1] for i in range(10000)}
    monkeypatch.setattr(gw, "_pair_failures", {**stale, "203.0.113.5": [now] * (gw.PAIR_FAIL_LIMIT - 1)}, raising=False)
    gw._pair_failed("198.51.100.1", now=now)
    assert gw._pair_limited("203.0.113.5", now=now) is False
    gw._pair_failed("203.0.113.5", now=now)
    assert gw._pair_limited("203.0.113.5", now=now) is True, "the live counter survived the flood"
    assert len(gw._pair_failures) == 2


def test_a_damaged_code_file_is_no_code_and_never_a_500(lab):
    store = DP.pairing()
    far = '{"base_url": "x", "expires_at": %s, "mint": {"label": "tablet", "scopes": ["read"], "minted_by": "w"}}'
    for bad in ('{"base_url": "x", "expires_at": "soon", "mint": {}}', '["not", "a", "dict"]', '{"expires_at": null}',
                far % "Infinity", far % "NaN", far % ("9" * 400), "[" * 100000, b"\xff\xfe not utf-8"):
        code, _ = store.mint_deferred(BASE, "tablet", ("read",), "web-admin")
        (store._path(code).write_bytes if isinstance(bad, bytes) else store._path(code).write_text)(bad)
        assert "tablet" not in store.pending_mints()
        assert store.redeem(code) is None, bad
        code2, _ = store.mint_deferred(BASE, "tablet", ("read",), "web-admin")
        (store._path(code2).write_bytes if isinstance(bad, bytes) else store._path(code2).write_text)(bad)
        store.sweep()
        assert not store._path(code2).exists(), bad
    assert DP.admin_code("owner@example.com")["status"] == 200, "a damaged file never blocks the next code"


def test_two_exchanges_of_one_code_at_once_mint_one_phone(lab, monkeypatch):
    gw = _gateway()
    monkeypatch.setattr(gw, "_pairing_store", DP.pairing, raising=False)
    monkeypatch.setattr(gw, "_pair_failures", {}, raising=False)
    monkeypatch.setattr(gw, "device_receipt", lambda text: {"sent": 0}, raising=False)
    out = DP.admin_code("owner@example.com")

    async def both():
        return await asyncio.gather(gw.handle_pair_exchange(_PostReq({"code": out["pair_token"]})),
                                    gw.handle_pair_exchange(_PostReq({"code": out["pair_token"]})))
    got = sorted(r.status for r in asyncio.run(both()))
    assert got == [200, 400], got
    assert len(phones(lab)) == 1


def test_a_successful_exchange_logs_neither_the_code_nor_the_token(lab, monkeypatch, caplog):
    import logging
    gw = _gateway()
    monkeypatch.setattr(gw, "_pairing_store", DP.pairing, raising=False)
    monkeypatch.setattr(gw, "_pair_failures", {}, raising=False)
    monkeypatch.setattr(gw, "device_receipt", lambda text: {"sent": 0}, raising=False)
    out = DP.admin_code("owner@example.com")
    with caplog.at_level(logging.DEBUG):
        r = asyncio.run(gw.handle_pair_exchange(_PostReq({"code": out["pair_token"]})))
    token = json.loads(r.body.decode())["token"]
    assert r.status == 200 and "a pairing code was redeemed" in caplog.text, caplog.text
    for secret in (token, code_of(out), out["pair_token"]):
        assert secret not in caplog.text


def test_code_files_are_named_by_digest_and_a_file_name_is_never_a_code(lab):
    store = DP.pairing()
    code, _ = store.mint_deferred(BASE, DP.ADMIN_PHONE_LABEL, DP.ADMIN_PHONE_SCOPES, DP.MINTED_BY)
    files = list((lab / "state" / "pairing").glob("*.json"))
    assert files and all(code not in p.name for p in files) and all(len(p.stem) == 64 for p in files)
    assert store.redeem(files[0].stem) is None, "whoever can list the folder cannot redeem by the file's name"
    assert files[0].exists() and phones(lab) == []
    assert store.redeem(code)["mint"]["label"] == DP.ADMIN_PHONE_LABEL


def test_the_fleet_bearer_upgrade_route_cannot_touch_the_admin_phone(lab, monkeypatch):
    gw = _gateway()
    store = DeviceStore(lab / "state" / "devices")
    monkeypatch.setattr(gw, "_device_store", lambda: store, raising=False)
    did, token = store.mint(DP.ADMIN_PHONE_LABEL, DP.ADMIN_PHONE_SCOPES, minted_by=DP.MINTED_BY)
    req = _PostReq({"label": DP.ADMIN_PHONE_LABEL, "scopes": ["read"]})
    req.get = lambda k, d=None: {"id": "legacy", "label": "legacy-fleet-token", "scopes": ["*"]} if k == "principal" else d
    r = asyncio.run(gw.handle_device_upgrade(req))
    assert r.status == 403 and "admin phone" in json.loads(r.body.decode())["error"]
    assert store.resolve(token) is not None, "not revoked"
    assert [d["id"] for d in phones(lab)] == [did]


def test_a_read_only_device_named_like_the_phone_blocks_nothing(lab):
    DeviceStore(lab / "state" / "devices").mint(DP.ADMIN_PHONE_LABEL, ["read"], minted_by="cli")
    out = DP.admin_code("owner@example.com")
    assert out["status"] == 200
    token, why = DP.redeem_mint(DP.pairing().redeem(code_of(out)))
    assert token and why is None


def test_a_receipt_in_plain_words_on_redeem_and_on_revoke_never_the_code_or_token(lab, monkeypatch):
    (lab / "state").mkdir(exist_ok=True)
    (lab / "state" / "shaw-location.json").write_text('{"tz": "America/New_York", "label": "ET"}')
    monkeypatch.delenv("ORCHESTRA_OPERATOR_TZ", raising=False)
    monkeypatch.delenv("ORCHESTRA_OPERATOR_LOCATION_FILE", raising=False)
    gw = _gateway()
    sent = []
    monkeypatch.setattr(gw, "_pairing_store", DP.pairing, raising=False)
    monkeypatch.setattr(gw, "_pair_failures", {}, raising=False)
    monkeypatch.setattr(gw, "device_receipt", lambda text: sent.append(text) or {"sent": 1}, raising=False)
    out = DP.admin_code("owner@example.com")
    r = asyncio.run(gw.handle_pair_exchange(_PostReq({"code": out["pair_token"]})))
    token = json.loads(r.body.decode())["token"]
    assert len(sent) == 1 and sent[0].startswith("A new admin phone was paired at ") and " ET." in sent[0], sent
    did = phones(lab)[0]["id"]
    assert DP.revoke(did, "owner@example.com")["status"] == 200
    assert len(sent) == 1, "the core's revoke pushes nothing itself: the API asks the gateway (/device/revoked)"
    _api_peer(gw, monkeypatch, lab)
    r = asyncio.run(gw.handle_device_revoked(_PostReq({"device_id": did})))
    assert r.status == 202, r.body
    assert len(sent) == 2 and DP.ADMIN_PHONE_LABEL in sent[1] and " ET." in sent[1], sent
    for text in sent:
        assert token not in text and code_of(out) not in text and out["pair_token"] not in text


LEGACY_P = {"id": "legacy", "label": "legacy-fleet-token", "scopes": ["*"]}


def _api_peer(gw, monkeypatch, lab, principal=LEGACY_P, api=True):
    monkeypatch.setattr(gw, "_authorized", lambda r: True, raising=False)
    monkeypatch.setattr(gw, "_resolved_principal", lambda r: (None, principal), raising=False)
    monkeypatch.setattr(gw, "_peer_is_api", lambda r: api, raising=False)
    monkeypatch.setattr(gw, "_device_store", lambda: DeviceStore(lab / "state" / "devices"), raising=False)


def test_the_revoke_receipt_route_serves_only_the_api_for_a_device_just_revoked_once(lab, monkeypatch):
    gw = _gateway()
    sent = []
    monkeypatch.setattr(gw, "device_receipt", lambda text: sent.append(text) or {"sent": 1}, raising=False)
    store = DeviceStore(lab / "state" / "devices")
    did, _ = store.mint("tablet", ["read"])

    def call(body):
        return asyncio.run(gw.handle_device_revoked(_PostReq(body)))

    _api_peer(gw, monkeypatch, lab)
    assert call({"device_id": did}).status == 409, "not revoked: nothing to receipt"
    store.revoke(did)
    for who, api in ((LEGACY_P, False), ({"id": "d1", "label": "shaw-iphone", "scopes": ["admin"]}, True),
                     (None, True)):
        _api_peer(gw, monkeypatch, lab, principal=who, api=api)
        assert call({"device_id": did}).status == 403, (who, api)
        assert call({"device_id": "0123456789abcdef"}).status == 403, "refused before any lookup: no 404 oracle"
        assert call({"device_id": "../x"}).status == 403
    monkeypatch.setattr(gw, "_authorized", lambda r: False, raising=False)
    assert call({"device_id": did}).status == 401
    assert sent == [], "a refused caller pushes nothing"
    _api_peer(gw, monkeypatch, lab)
    assert call({"device_id": "../x"}).status == 400
    assert call(["x"]).status == 400
    assert call({"device_id": "0123456789abcdef"}).status == 404
    assert call({"device_id": did}).status == 202
    assert len(sent) == 1 and "(tablet)" in sent[0], sent
    assert call({"device_id": did}).status == 409, "once per device"
    assert len(sent) == 1
    old, _ = store.mint("old", ["read"])
    store.revoke(old)
    rec = store._read_by_id(old)
    rec["revoked_at"] = time.time() - gw.REVOKED_RECEIPT_WINDOW_S - 5
    store._write(rec)
    assert call({"device_id": old}).status == 409, "a revoke long ago is not receipted again"
    assert len(sent) == 1


def test_the_revoke_receipt_route_needs_the_admin_scope_and_the_core_revoke_pushes_nothing(lab, monkeypatch):
    gw = _gateway()
    assert gw.ROUTE_SCOPES[("POST", "/device/revoked")] == "admin"
    did, _ = DeviceStore(lab / "state" / "devices").mint("tablet", ["read"])
    monkeypatch.setattr(gw, "device_receipt", lambda text: 1 / 0, raising=False)
    assert DP.revoke(did, "owner@example.com")["status"] == 200
    assert not hasattr(DP, "receipt"), "the in-process receipt is gone (one APNs token per revoke)"


def test_device_receipt_says_why_nothing_went_out_and_never_raises(lab, monkeypatch):
    gw = _gateway()
    import scripts.apns_sender as A

    class _Cfg:
        def problem(self):
            return "not_configured"
    monkeypatch.setattr(A, "load_config", lambda: _Cfg())
    assert gw.device_receipt("x") == {"sent": 0, "reason": "not_configured"}
    monkeypatch.setattr(A, "load_config", lambda: 1 / 0)
    assert gw.device_receipt("x")["sent"] == 0


# The CLI with answer_caller's chain readers replaced (as #976's reopen-voice tests do): as the API service (no agent)
# or as an agent seat, whatever seat runs pytest. Everything below it is the REAL refusal path.
_AS_CALLER = ("import sys, runpy; sys.path.insert(0, {here!r}); import answer_caller as A; "
              "A.self_caller = lambda: A.Caller({agents!r}, False, 'test'); "
              "A.runtime_above = lambda pid=None, proc=None: {runtime!r}; "
              "sys.argv = [{cli!r}] + sys.argv[1:]; runpy.run_path({cli!r}, run_name='__main__')")


def _cli(lab, *argv, agents=(), runtime=""):
    import os
    import subprocess
    import sys
    here = str(ROOT / "scripts")
    code = _AS_CALLER.format(here=here, cli=str(ROOT / "scripts" / "device_pair.py"), agents=tuple(agents),
                             runtime=runtime)
    env = {k: v for k, v in os.environ.items() if k not in ("ORCHESTRA_AGENT_ID", "TMUX_PANE")}
    env.update(ORCHESTRA_DIR=str(lab), ORCHESTRA_PUBLIC_URL=BASE)
    p = subprocess.run([sys.executable, "-c", code, *argv], env=env, capture_output=True, text=True, timeout=60)
    return p.returncode, json.loads(p.stdout)


def test_a_real_agent_chain_can_neither_mint_nor_revoke(lab):
    did, token = DeviceStore(lab / "state" / "devices").mint("tablet", ["read"])
    for agents, runtime, why in ((("dev",), "", "agent:dev"), ((), "claude", "agent_runtime:claude")):
        rc, out = _cli(lab, "admin-code", "--login=x", agents=agents, runtime=runtime)
        assert rc == 4 and out["status"] == 403 and out["why"] == why, out
        rc, out = _cli(lab, "revoke", "--id", did, "--login=x", agents=agents, runtime=runtime)
        assert rc == 4 and out["status"] == 403 and out["why"] == why, out
    assert DeviceStore(lab / "state" / "devices").resolve(token) is not None
    rc, out = _cli(lab, "admin-code", "--login=x", "--peer", "unknown")
    assert rc == 4 and out["why"].startswith("caller_unknown"), "an unreadable peer is never a person"
    rc, out = _cli(lab, "revoke", "--id", did, "--login=x")
    assert rc == 0 and out["revoked"] is True, "the API service itself, with no agent anywhere"


def test_a_device_label_in_a_receipt_is_short_and_printable(lab):
    text = DP.revoked_text("x" * 500 + "\n\x1b[31mEVIL")
    label = text[text.index("(") + 1:text.index(")")]
    assert len(label) == 40 and label.endswith("…") and "\n" not in text and "\x1b" not in text, label
    assert "(shaw-iphone)" in DP.revoked_text("shaw-iphone")
    assert "(unnamed)" in DP.revoked_text("\n")
    assert "(abc)" in DP.revoked_text("a\x1bb\u202ec\u200b"), "control, bidi and zero-width characters are dropped"


def test_a_code_that_cannot_be_spent_is_never_redeemed(lab, monkeypatch):
    """Single use rests on the unlink: a redeem returns the code's contents only after its file is gone, so of two
    redeemers only the one whose unlink succeeded mints (an unlink that fails, e.g. lost to the other, gives None)."""
    out = DP.admin_code("owner@example.com")
    store = DP.pairing()
    with monkeypatch.context() as m:
        m.setattr(pathlib.Path, "unlink", lambda self, *a, **k: (_ for _ in ()).throw(FileNotFoundError(self)))
        assert store.redeem(code_of(out)) is None
    assert store.redeem(code_of(out))["mint"]["label"] == DP.ADMIN_PHONE_LABEL, "the file was still there"
