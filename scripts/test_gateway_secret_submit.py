"""Secure forms in the apps: the gateway half.

  G1  /pending-approvals serves a secret_form card (its spec, never a value) only to a client that sends
      X-Client-Capabilities: secret_form. Older apps never see a card they cannot answer.
  G2  POST /secret-submit {card_id, fields} hands the values to scripts/secret_store.py over STDIN, the same store
      the dashboard's /api/secrets/<id>/submit uses. Only an operator device may call it. The value never reaches a
      log, a response or an error.
  G3  /gateway/capabilities advertises "secret_submit".

Runs the REAL app (scope middleware included) and the REAL store CLI as a child process, against a scratch data
dir. The only stand-in is the seat resume (no pane inject from a test): a wrapper script stubs it and records it.
The SENTINEL value is grepped for in every log record, stdout/stderr, the responses, the approvals db and the audit.
"""
import asyncio
import json
import logging
import os
import sqlite3
import stat
import sys
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scripts.watch_gateway as G  # noqa: E402
import secret_store as ss  # noqa: E402
from approval_schema import ApprovalStore  # noqa: E402

SENTINEL = "SENTINEL-5b1e77-do-not-log"
SEAT = "seat-a"
SCRIPTS = os.path.dirname(os.path.abspath(__file__))

FLEET = {"id": "legacy", "label": "fleet", "scopes": ["*"]}
OWNER = {"id": "dev-owner", "label": "headset", "scopes": ["read", "approve", "ptt", "owner"]}
ADMIN = {"id": "dev-admin", "label": "mac", "scopes": ["read", "approve", "message", "admin"]}
APPROVER = {"id": "dev-svc", "label": "api-questionnaires", "scopes": ["read", "approve"]}
READER = {"id": "dev-read", "label": "quest", "scopes": ["read"]}
TOKENS = {"fleet": FLEET, "owner": OWNER, "admin": ADMIN, "approver": APPROVER, "read": READER}

CAN = {"X-Client-Capabilities": "hydrates-multipart, secret_form"}

_WRAPPER = """
import sys
sys.path.insert(0, {scripts!r})
import secret_store as ss
def _resume(card_id, store):
    with open({resumed!r}, "a") as f:
        f.write(card_id + "\\n")
ss._resume = _resume
sys.exit(ss.main(sys.argv[1:]))
"""


@pytest.fixture
def env(monkeypatch, tmp_path, caplog):
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    monkeypatch.setenv("ORCHESTRA_DIR", str(data))
    monkeypatch.delenv("ORCH_DIR", raising=False)
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    monkeypatch.setenv("NTFY_TOKEN_FILE", str(tmp_path / "no-such-token"))
    store = ApprovalStore()
    store.migrate()
    resumed = tmp_path / "resumed.txt"
    wrapper = tmp_path / "store_wrapper.py"
    wrapper.write_text(_WRAPPER.format(scripts=SCRIPTS, resumed=str(resumed)))
    monkeypatch.setattr(G, "SECRET_STORE_SCRIPT", str(wrapper), raising=False)
    monkeypatch.setattr(G, "resolve_principal",
                        lambda request: TOKENS.get(request.headers.get("Authorization", "")[len("Bearer "):]))
    monkeypatch.setattr(G, "_perm_pseudo_rows", lambda: [])
    caplog.set_level(logging.DEBUG)
    return {"store": store, "db": data / "state" / "tasks.db", "root": data / "state" / "secrets",
            "resumed": resumed, "caplog": caplog}


def _card(env, **kw):
    args = dict(seat=SEAT, name="GHL_PASSWORD", kind="password", label="Sign in to GoHighLevel", purpose="login",
                store=env["store"])
    args.update(kw)
    return ss.request(**args)


def _call(method, path, token="fleet", headers=None, body=None):
    async def go():
        async with TestClient(TestServer(G.build_app())) as c:
            h = dict(headers or {})
            if token:
                h["Authorization"] = f"Bearer {token}"
            r = await c.request(method, path, headers=h, data=body)
            raw = await r.read()
            try:
                return r.status, json.loads(raw)
            except ValueError:
                return r.status, raw.decode("utf-8", "replace")
    return asyncio.run(go())


def _submit(card_id, fields, token="fleet"):
    return _call("POST", "/secret-submit", token=token, body=json.dumps({"card_id": card_id, "fields": fields}))


def _no_sentinel_anywhere(env, capfd, *responses):
    hits = []
    for rec in env["caplog"].records:
        if SENTINEL in rec.getMessage():
            hits.append(f"log:{rec.name}")
    out = capfd.readouterr()
    if SENTINEL in out.out or SENTINEL in out.err:
        hits.append("stdout/stderr")
    for r in responses:
        if SENTINEL in json.dumps(r, default=str):
            hits.append("response")
    con = sqlite3.connect(env["db"])
    for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        for row in con.execute(f"SELECT * FROM {t}"):
            if any(SENTINEL in str(v) for v in row):
                hits.append(f"db:{t}")
    for p in env["root"].rglob("audit.jsonl"):
        if SENTINEL in p.read_text():
            hits.append(str(p))
    assert hits == [], f"sentinel leaked into {hits}"


def _submit_lines(env):
    return [r.getMessage() for r in env["caplog"].records if "[secret-submit" in r.getMessage()]


# ---- G1: the list ---------------------------------------------------------------------------------------

def test_an_app_that_cannot_answer_a_secure_form_never_gets_one(env):
    rid = _card(env)
    for headers in (None, {"X-Client-Capabilities": "hydrates-multipart"}, {"X-Client-Capabilities": ""}):
        st, body = _call("GET", "/pending-approvals", headers=headers)
        assert st == 200 and rid not in [r["id"] for r in body["pending"]], headers


def test_an_app_that_can_answer_gets_the_card_with_its_spec(env):
    rid = _card(env)
    st, body = _call("GET", "/pending-approvals", headers=CAN)
    row = next(r for r in body["pending"] if r["id"] == rid)
    spec = ss.spec_of(env["store"].get(rid))
    assert row["kind"] == "secret_form" and row["question"] == "Sign in to GoHighLevel"
    assert row["menu"] == {"secret": {k: spec[k] for k in ("name", "kind", "fields", "purpose", "seat", "expires_at",
                                                           "digits")}}
    assert row["menu"]["secret"]["digits"] is False and "link" not in row   # a form's link is menu.secret.link


def test_the_served_spec_is_rebuilt_from_known_keys_only(env):
    """A hand-written row cannot ride anything else out on the card: only the six spec keys (and digits / link when
    well formed) are served."""
    rid = _card(env)
    row = env["store"].get(rid)
    menu = json.loads(row["menu"])
    menu["secret"]["value"] = SENTINEL
    menu["extra"] = SENTINEL
    con = sqlite3.connect(env["db"])
    con.execute("UPDATE approval_requests SET menu=? WHERE id=?", (json.dumps(menu), rid))
    con.commit()
    con.close()
    st, body = _call("GET", "/pending-approvals", headers=CAN)
    served = next(r for r in body["pending"] if r["id"] == rid)
    assert SENTINEL not in json.dumps(served)
    assert sorted(served["menu"]["secret"]) == ["digits", "expires_at", "fields", "kind", "name", "purpose", "seat"]


def test_ordinary_cards_are_served_to_both_kinds_of_app(env):
    rid = env["store"].create(from_agent=SEAT, question="Ship it?", worker_kind="pane", options=["Yes", "No"])
    for headers in (None, CAN):
        st, body = _call("GET", "/pending-approvals", headers=headers)
        assert rid in [r["id"] for r in body["pending"]]


# ---- G3: capabilities -----------------------------------------------------------------------------------

def test_capabilities_advertise_secret_submit(env):
    st, body = _call("GET", "/gateway/capabilities")
    assert st == 200 and "secret_submit" in body["features"]


def test_the_route_needs_approve_scope():
    assert G.ROUTE_SCOPES[("POST", "/secret-submit")] == "approve"


def test_the_default_store_is_the_one_the_dashboard_uses():
    assert os.path.realpath(G.SECRET_STORE_SCRIPT) == os.path.realpath(os.path.join(SCRIPTS, "secret_store.py"))


# ---- G2: who may submit ---------------------------------------------------------------------------------

@pytest.mark.parametrize("token", ["fleet", "owner", "admin"])
def test_an_operator_device_stores_the_value(env, capfd, token):
    rid = _card(env)
    st, body = _submit(rid, {"value": SENTINEL}, token=token)
    assert st == 200, body
    assert body == {"status": "stored", "id": rid, "name": "GHL_PASSWORD", "stored": ["GHL_PASSWORD"],
                    "bytes": [len(SENTINEL)]}
    f = env["root"] / SEAT / "GHL_PASSWORD"
    assert f.is_file() and stat.S_IMODE(f.stat().st_mode) == 0o600
    assert ss.read(SEAT, "GHL_PASSWORD") == SENTINEL
    assert env["store"].get(rid)["status"] != "pending"
    audit = [json.loads(x) for x in (env["root"] / "audit.jsonl").read_text().splitlines()]
    assert any(a.get("event") == "stored" and a.get("submitted_by") == f"device:{TOKENS[token]['id']}" for a in audit), audit
    assert _submit_lines(env) == [l for l in _submit_lines(env) if f"card={rid}" in l and "fields=value" in l
                                  and f"bytes={len(SENTINEL)}" in l and "result=stored" in l]
    assert len(_submit_lines(env)) == 1
    _no_sentinel_anywhere(env, capfd, body)


def test_the_seat_is_resumed_after_the_answer(env):
    rid = _card(env)
    assert _submit(rid, {"value": SENTINEL})[0] == 200
    for _ in range(50):
        if env["resumed"].exists():
            break
        asyncio.run(asyncio.sleep(0.1))
    assert env["resumed"].read_text().split() == [rid]


@pytest.mark.parametrize("token", ["approver"])
def test_a_device_that_is_not_the_operators_is_refused_before_the_body_is_read(env, capfd, token):
    """An approve-scoped service or agent token answers cards, but never types a secret for the operator."""
    rid = _card(env)
    st, body = _submit(rid, {"value": SENTINEL}, token=token)
    assert (st, body) == (403, {"error": "not_admin"})
    assert env["store"].get(rid)["status"] == "pending" and not (env["root"] / SEAT).exists()
    assert any("result=not_admin" in l for l in _submit_lines(env))
    _no_sentinel_anywhere(env, capfd, body)


def test_a_read_only_device_and_no_token_are_refused(env, capfd):
    rid = _card(env)
    assert _submit(rid, {"value": SENTINEL}, token="read")[0] == 403
    assert _submit(rid, {"value": SENTINEL}, token=None)[0] == 401
    assert env["store"].get(rid)["status"] == "pending"
    _no_sentinel_anywhere(env, capfd)


# ---- G2: refusals carry the store's answer, never a value -----------------------------------------------

def test_an_expired_form_is_refused(env, capfd):
    rid = _card(env, now=datetime.now(timezone.utc) - timedelta(hours=25))
    st, body = _submit(rid, {"value": SENTINEL})
    assert (st, body) == (410, {"error": "expired", "id": rid})
    assert not (env["root"] / SEAT / "GHL_PASSWORD").exists()
    _no_sentinel_anywhere(env, capfd, body)


def test_an_answered_form_is_refused(env, capfd):
    rid = _card(env)
    assert _submit(rid, {"value": "first-value"})[0] == 200
    st, body = _submit(rid, {"value": SENTINEL})
    assert (st, body) == (409, {"error": "not_pending", "id": rid})
    assert ss.read(SEAT, "GHL_PASSWORD") == "first-value"
    _no_sentinel_anywhere(env, capfd, body)


def test_an_ordinary_card_is_not_a_form(env, capfd):
    rid = env["store"].create(from_agent=SEAT, question="Ship it?", worker_kind="pane", options=["Yes", "No"])
    st, body = _submit(rid, {"value": SENTINEL})
    assert (st, body) == (404, {"error": "not_found", "id": rid})
    assert env["store"].get(rid)["status"] == "pending"
    _no_sentinel_anywhere(env, capfd, body)


def test_wrong_field_names_are_refused_with_the_names_wanted(env, capfd):
    rid = _card(env)
    st, body = _submit(rid, {"password": SENTINEL})
    assert (st, body) == (400, {"error": "bad_fields", "id": rid, "detail": "send exactly: value"})
    _no_sentinel_anywhere(env, capfd, body)


@pytest.mark.parametrize("raw,code", [
    ('{"card_id": "apr_x", "fields": {"value": "' + SENTINEL + '"', "bad_body"),       # truncated JSON
    ("SENTINEL-5b1e77-do-not-log not json", "bad_body"),
    (json.dumps({"card_id": "apr_x", "fields": [SENTINEL]}), "bad_fields"),
    (json.dumps({"card_id": "apr_x", "fields": {"Value": SENTINEL}}), "bad_fields"),
    (json.dumps({"card_id": "apr_x", "fields": {"value": ""}}), "bad_fields"),
    (json.dumps({"card_id": "apr_x", "fields": {"value": 5}}), "bad_fields"),
    ('{"card_id": "apr_x", "fields": {"value": "SENTINEL-5b1e77-do-not-log\\ud800"}}', "bad_fields"),
    (json.dumps({"card_id": "apr_x", "fields": {f"f{i}": SENTINEL for i in range(5)}}), "bad_fields"),
    (json.dumps({"card_id": "../" + SENTINEL, "fields": {"value": SENTINEL}}), "bad_card"),
    (json.dumps({"fields": {"value": SENTINEL}}), "bad_card"),
])
def test_a_malformed_body_is_refused_without_echoing_it(env, capfd, raw, code):
    st, body = _call("POST", "/secret-submit", body=raw)
    assert st == 400 and body["error"] == code, body
    assert not env["root"].exists() or not (env["root"] / SEAT).exists()
    _no_sentinel_anywhere(env, capfd, body)


def test_a_body_over_64_kb_is_refused(env, capfd):
    rid = _card(env)
    raw = json.dumps({"card_id": rid, "fields": {"value": SENTINEL + "x" * 70000}})
    st, body = _call("POST", "/secret-submit", body=raw)
    assert (st, body) == (413, {"error": "too_big"})
    assert env["store"].get(rid)["status"] == "pending"
    _no_sentinel_anywhere(env, capfd, body)


def test_a_store_that_dies_without_a_verdict_is_a_plain_failure(env, capfd, monkeypatch, tmp_path):
    dead = tmp_path / "dead.py"
    dead.write_text("import sys; sys.stdin.read(); sys.exit(3)\n")
    monkeypatch.setattr(G, "SECRET_STORE_SCRIPT", str(dead), raising=False)
    rid = _card(env)
    st, body = _submit(rid, {"value": SENTINEL})
    assert (st, body) == (500, {"error": "store_failed", "id": rid})
    _no_sentinel_anywhere(env, capfd, body)


def test_a_store_that_hangs_times_out(env, capfd, monkeypatch, tmp_path):
    hang = tmp_path / "hang.py"
    hang.write_text("import sys, time; sys.stdin.read(); time.sleep(30)\n")
    monkeypatch.setattr(G, "SECRET_STORE_SCRIPT", str(hang), raising=False)
    monkeypatch.setattr(G, "SECRET_STORE_TIMEOUT_S", 1.0, raising=False)
    rid = _card(env)
    st, body = _submit(rid, {"value": SENTINEL})
    assert (st, body) == (500, {"error": "store_failed", "id": rid})
    _no_sentinel_anywhere(env, capfd, body)


def test_the_value_goes_to_the_store_on_stdin_never_argv(env, monkeypatch):
    import subprocess
    seen = {}
    real = subprocess.Popen

    def spy(argv, **kw):
        seen["argv"] = list(argv)
        return real(argv, **kw)
    monkeypatch.setattr(subprocess, "Popen", spy)
    rid = _card(env)
    assert _submit(rid, {"value": SENTINEL}, token="owner")[0] == 200
    assert SENTINEL not in " ".join(seen["argv"])
    assert seen["argv"][2:] == ["submit", "--surface", "phone", "--device", "dev-owner:headset",
                                "--card", rid, "--by", "device:dev-owner"]


def test_the_app_and_device_are_recorded_as_where_it_was_typed(env):
    rid = _card(env)
    assert _call("POST", "/secret-submit", token="owner",
                 body=json.dumps({"card_id": rid, "fields": {"value": "v"}, "surface": "watch"}))[0] == 200
    row = env["store"].get(rid)
    assert row["answer_surface"] == "watch" and row["answer_device"] == "dev-owner:headset", row
    audit = [json.loads(x) for x in (env["root"] / "audit.jsonl").read_text().splitlines()]
    assert audit[-1]["surface"] == "watch"


def test_a_label_the_store_would_refuse_falls_back_to_the_device_id(env, monkeypatch):
    odd = {"id": "dev-odd", "label": "Shaw\u2019s iPhone \U0001F4F1", "scopes": ["read", "approve", "owner"]}
    monkeypatch.setitem(TOKENS, "odd", odd)
    rid = _card(env)
    assert _submit(rid, {"value": "v"}, token="odd")[0] == 200
    assert env["store"].get(rid)["answer_device"] == "dev-odd"


def test_a_non_ascii_value_is_stored_exactly(env):
    value = "p\u00e4ss\u2019w\u00f6rd-\u6f22\u5b57-\U0001F511"
    rid = _card(env)
    assert _submit(rid, {"value": value})[0] == 200
    assert ss.read(SEAT, "GHL_PASSWORD") == value


def test_a_non_ascii_value_survives_a_latin1_locale(env, monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "latin-1")
    value = "p\u00e4ss-\u6f22\u5b57"
    rid = _card(env)
    assert _submit(rid, {"value": value})[0] == 200
    assert ss.read(SEAT, "GHL_PASSWORD") == value


def test_an_admin_device_without_approve_is_refused(env, monkeypatch):
    monkeypatch.setitem(TOKENS, "adminonly", {"id": "dev-ao", "label": "x", "scopes": ["read", "admin"]})
    rid = _card(env)
    assert _submit(rid, {"value": SENTINEL}, token="adminonly")[0] == 403
    assert env["store"].get(rid)["status"] == "pending"


def test_a_chunked_body_over_64_kb_is_refused(env, capfd):
    """No Content-Length: the cap inside the read loop is what refuses it."""
    rid = _card(env)
    raw = json.dumps({"card_id": rid, "fields": {"value": SENTINEL + "x" * 70000}}).encode()

    async def chunks():
        for i in range(0, len(raw), 8192):
            yield raw[i:i + 8192]

    async def go():
        async with TestClient(TestServer(G.build_app())) as c:
            r = await c.post("/secret-submit", data=chunks(), headers={"Authorization": "Bearer fleet"})
            return r.status, await r.json()
    st, body = asyncio.run(go())
    assert (st, body) == (413, {"error": "too_big"})
    assert env["store"].get(rid)["status"] == "pending"
    _no_sentinel_anywhere(env, capfd, body)


def test_a_body_that_cannot_be_read_is_a_fixed_code(env, capfd, monkeypatch):
    async def broken(request, cap):
        raise ValueError("Unexpected bytes " + SENTINEL)
    monkeypatch.setattr(G, "_read_body_capped", broken)
    st, body = _call("POST", "/secret-submit", body="{}")
    assert (st, body) == (400, {"error": "bad_body"})
    _no_sentinel_anywhere(env, capfd, body)


def test_a_deeply_nested_body_is_bad_body_not_a_crash(env):
    st, body = _call("POST", "/secret-submit", body="[" * 50000)
    assert (st, body) == (400, {"error": "bad_body"})


# ---- G1: every other way a card reaches an app -----------------------------------------------------------

def test_opening_a_form_by_id_shows_no_spec_to_an_app_that_cannot_answer_it(env):
    """A push tap on build 382 opens GET /approvals/<id>: the question, nothing to press, no form."""
    rid = _card(env)
    st, body = _call("GET", f"/approvals/{rid}")
    row = body["approval"]
    assert st == 200 and row["options"] == [] and row["menu"]["read_only"] is True
    assert "secret" not in row["menu"] and "GHL_PASSWORD" not in json.dumps(row["menu"])


def test_opening_a_form_by_id_gives_a_capable_app_the_rebuilt_spec(env):
    rid = _card(env)
    con = sqlite3.connect(env["db"])
    menu = json.loads(env["store"].get(rid)["menu"])
    menu["secret"]["value"] = SENTINEL
    con.execute("UPDATE approval_requests SET menu=? WHERE id=?", (json.dumps(menu), rid))
    con.commit()
    con.close()
    st, body = _call("GET", f"/approvals/{rid}", headers=CAN)
    assert st == 200 and SENTINEL not in json.dumps(body)
    assert sorted(body["approval"]["menu"]["secret"]) == sorted(G.SECRET_SPEC_KEYS + ("digits",))


@pytest.mark.parametrize("bad", [{"fields": "value"}, {"name": 5}, {"fields": []}, {"expires_at": None}])
def test_a_malformed_spec_is_never_served_and_does_not_blank_the_list(env, bad):
    rid = _card(env)
    other = env["store"].create(from_agent=SEAT, question="Ship it?", worker_kind="pane", options=["Yes", "No"])
    menu = json.loads(env["store"].get(rid)["menu"])
    menu["secret"].update(bad)
    con = sqlite3.connect(env["db"])
    con.execute("UPDATE approval_requests SET menu=? WHERE id=?", (json.dumps(menu), rid))
    con.commit()
    con.close()
    st, body = _call("GET", "/pending-approvals", headers=CAN)
    ids = [r["id"] for r in body["pending"]]
    assert rid not in ids and other in ids
