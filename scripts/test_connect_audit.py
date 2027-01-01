"""One-button Connect: the audit lines (contract/notes/connect.md "Audit").

One whole lifecycle on the real gateway app (fenced with connect_testkit): a refused launch, a failed callback, a
good Connect, a refresh, a rotation, a dead token with its re-Connect card, a raw-read refusal and a revoke. Then:

  - every Connect event is one of the documented ones, with its documented keys
  - no line has a key named like a secret, and no line holds any secret value: the client secret, the code, the
    refresh and access tokens (old and rotated), or any episode's launch token, state, verifier or nonce
"""
import json
import os
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import connect_store as cs  # noqa: E402
import connect_testkit as K  # noqa: E402
import oauth_tokens as ot  # noqa: E402
import secret_store as ss  # noqa: E402
import test_gateway_connect as T  # noqa: E402

env = T.env                       # the same fenced fixture as the gateway tests
ROTATED = "SENTINEL-rotated-refresh-8f20"

#: event -> the keys it must carry (the design's section 6, plus what each line needs to be read back)
DOCUMENTED = {
    "connect_started": {"episode", "seat", "provider", "scopes", "device"},
    "connect_launched": {"episode", "provider", "via"},
    "connect_callback": {"provider", "result"},
    "stored": {"fp", "kind", "surface", "seat", "name"},
    "token_refreshed": {"fp", "seat", "name"},
    "token_dead": {"reason", "seat", "name"},
    "reconnect_carded": {"seat", "name", "card_id"},
    "revoked": {"fp", "seat", "name"},
    "revoke_failed": {"fp", "seat", "name", "provider_status"},
    "read_refused": {"seat", "name", "kind"},
    # the secret store's own lines, written on the same paths
    "read": {"seat", "name", "fp"},
}
SECRET_KEYS = {"code", "state", "token", "verifier", "code_verifier", "nonce", "refresh_token", "access_token",
               "client_secret", "id_token", "launch", "t", "cookie"}


def test_the_whole_lifecycle_audits_only_documented_lines_and_no_secret(env, monkeypatch):
    needles = set(K.secret_values()) | {ROTATED}
    # a refused launch
    assert T._call("GET", "/connect/google/start?t=" + "x" * 43, token=None)[0] == 400
    # a failed callback (account mismatch), then a good Connect
    env["google"].claims = {"email": "intruder@example.com"}
    rid = K.card(env["store"])
    st, body, _ = T._start(rid, client="web")
    needles.add(parse_qs(urlsplit(body["launch_url"]).query)["t"][0])
    loc, state, cookie, ep = T._launch(env, rid, client="web")
    e = cs.get(ep)
    needles |= {state, e["verifier"], e["nonce"]}
    T._callback(state, cookie)
    env["google"].claims = {}
    loc, state, cookie, ep = T._launch(env, rid)
    e = cs.get(ep)
    needles |= {state, e["verifier"], e["nonce"]}
    assert T._callback(state, cookie)[0] == 302
    # a refresh, a rotation, a raw-read refusal
    monkeypatch.setattr(ot, "_CACHE", {})
    ot.access_token(K.SEAT, K.TOKEN_NAME)
    monkeypatch.setattr(ot, "_CACHE", {})
    env["google"].refresh_answer = (200, {"access_token": K.SENTINEL_ACCESS, "expires_in": 3599,
                                          "refresh_token": ROTATED})
    ot.access_token(K.SEAT, K.TOKEN_NAME)
    with pytest.raises(ss.SecretError):
        ss.read(K.SEAT, K.TOKEN_NAME)
    # dead, re-Connect card, revoke
    monkeypatch.setattr(ot, "_CACHE", {})
    env["google"].refresh_answer = (400, {"error": "invalid_grant"})
    with pytest.raises(ot.TokenError):
        ot.access_token(K.SEAT, K.TOKEN_NAME)
    ot.revoke(K.SEAT, K.TOKEN_NAME)

    lines = [json.loads(x) for x in (env["root"] / "audit.jsonl").read_text().splitlines()]
    events = [a["event"] for a in lines]
    for ev in ("connect_started", "connect_launched", "connect_callback", "stored", "token_refreshed",
               "token_dead", "reconnect_carded", "revoked", "read_refused"):
        assert ev in events, f"the lifecycle never wrote {ev}"
    results = {a["result"] for a in lines if a["event"] == "connect_callback"}
    assert {"launch_unknown", "account_mismatch", "ok"} <= results
    for a in lines:
        assert a["event"] in DOCUMENTED, f"undocumented audit event {a['event']}"
        missing = DOCUMENTED[a["event"]] - set(a)
        assert not missing, f"{a['event']} lacks {missing}"
        assert not (SECRET_KEYS & set(a)), f"{a['event']} has a secret-named key {SECRET_KEYS & set(a)}"
    text = (env["root"] / "audit.jsonl").read_text()
    leaked = [n[:12] + "..." for n in needles if n and n in text]
    assert leaked == [], f"a secret value reached the audit: {leaked}"
    stored = [a for a in lines if a["event"] == "stored"]
    assert {a["surface"] for a in stored} == {"connect", "refresh"} and {a["kind"] for a in stored} == {"oauth_refresh"}
