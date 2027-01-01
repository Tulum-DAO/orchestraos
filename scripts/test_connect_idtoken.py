"""One-button Connect: the id_token check (scripts/connect_idtoken.py). One test per check.

The keys are generated in the test (connect_testkit); the JWKS fetcher is a local function, so nothing reaches the
network.
"""
import base64
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import connect_idtoken as IT  # noqa: E402
import connect_providers as cp  # noqa: E402
import connect_testkit as K  # noqa: E402

NONCE = "nonce-" + "n" * 40
G = cp.get("google")


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch):
    monkeypatch.setattr(IT, "_CACHE", {})


class Fetch:
    def __init__(self, kids=("kid-test-1",)):
        self.kids, self.calls = list(kids), 0

    def __call__(self, url):
        assert url == G.jwks_url
        self.calls += 1
        return {"keys": [K.jwk(k) for k in self.kids]}


def _claims(**over):
    now = int(time.time())
    c = {"iss": "https://accounts.google.com", "aud": K.CLIENT_ID, "sub": "1000000001", "email": K.ACCOUNT,
         "email_verified": True, "hd": K.HD, "iat": now, "exp": now + 3600, "nonce": NONCE}
    c.update(over)
    return {k: v for k, v in c.items() if v is not None}


def _verify(token, fetch=None, account=K.ACCOUNT, hd=K.HD, nonce=NONCE, now=None):
    return IT.verify(token, provider=G, client_id=K.CLIENT_ID, nonce=nonce, account=account, hd=hd,
                     fetch=fetch or Fetch(), now=now)


def _b64(d):
    return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()


def test_a_good_token_passes(env_free=None):
    claims, bad = _verify(K.sign(_claims()))
    assert bad is None and claims["email"] == K.ACCOUNT


def test_a_signature_by_another_key_is_refused():
    K.rsa_key("kid-other")
    tok = K.sign(_claims(), kid="kid-test-1", key_kid="kid-other")
    assert _verify(tok) == (None, "identity_mismatch")


def test_a_tampered_payload_is_refused():
    h, _c, s = K.sign(_claims()).split(".")
    forged = h + "." + _b64(_claims(email="intruder@example.net")) + "." + s
    assert _verify(forged) == (None, "identity_mismatch")


@pytest.mark.parametrize("alg", ["none", "HS256", "RS512", None])
def test_only_rs256_is_accepted(alg):
    # a VALID RS256 signature over a header that names another alg (or none): only the alg check refuses it
    assert _verify(K.sign(_claims(), alg=alg)) == (None, "identity_mismatch")


def test_an_unknown_kid_is_refused_after_one_refetch():
    f = Fetch()
    assert _verify(K.sign(_claims()), fetch=f)[1] is None and f.calls == 1
    tok = K.sign(_claims(), kid="kid-unknown", key_kid="kid-test-1")
    assert _verify(tok, fetch=f, now=time.time() + IT.REFETCH_MIN_S + 1) == (None, "identity_mismatch")
    assert f.calls == 2


def test_the_jwks_is_cached():
    f = Fetch()
    for _ in range(3):
        assert _verify(K.sign(_claims()), fetch=f)[1] is None
    assert f.calls == 1


def test_a_rotated_key_is_picked_up_by_the_refetch():
    K.rsa_key("kid-rotated")
    f = Fetch(kids=("kid-test-1",))
    assert _verify(K.sign(_claims()), fetch=f)[1] is None
    f.kids = ["kid-rotated"]
    tok = K.sign(_claims(), kid="kid-rotated")
    assert _verify(tok, fetch=f, now=time.time() + IT.REFETCH_MIN_S + 1)[1] is None and f.calls == 2


def test_an_unreachable_jwks_verifies_nothing():
    def down(url):
        raise OSError("unreachable")
    assert _verify(K.sign(_claims()), fetch=down) == (None, "identity_mismatch")


def test_the_issuer_must_be_google():
    assert _verify(K.sign(_claims(iss="https://accounts.example.net"))) == (None, "identity_mismatch")
    assert _verify(K.sign(_claims(iss="accounts.google.com")))[1] is None


def test_the_audience_must_be_our_client():
    assert _verify(K.sign(_claims(aud="another-client.apps.example.com"))) == (None, "identity_mismatch")
    assert _verify(K.sign(_claims(aud=[K.CLIENT_ID, "x"], azp="x"))) == (None, "identity_mismatch")
    assert _verify(K.sign(_claims(aud=[K.CLIENT_ID, "x"], azp=K.CLIENT_ID)))[1] is None


def test_an_expired_token_is_refused():
    now = int(time.time())
    assert _verify(K.sign(_claims(exp=now - IT.EXP_LEEWAY_S - 5))) == (None, "identity_mismatch")
    assert _verify(K.sign(_claims(exp=None))) == (None, "identity_mismatch")
    assert _verify(K.sign(_claims(exp=True))) == (None, "identity_mismatch")


def test_the_nonce_must_match():
    assert _verify(K.sign(_claims(nonce="nonce-" + "m" * 40))) == (None, "identity_mismatch")
    assert _verify(K.sign(_claims(nonce=None))) == (None, "identity_mismatch")


def test_the_email_must_be_verified():
    assert _verify(K.sign(_claims(email_verified=False))) == (None, "identity_mismatch")
    assert _verify(K.sign(_claims(email_verified=None))) == (None, "identity_mismatch")


def test_the_account_must_be_the_cards():
    assert _verify(K.sign(_claims(email="intruder@example.com"))) == (None, "account_mismatch")
    assert _verify(K.sign(_claims(email=K.ACCOUNT.upper())))[1] is None


def test_the_domain_must_be_the_cards():
    assert _verify(K.sign(_claims(hd="example.net"))) == (None, "hd_mismatch")
    assert _verify(K.sign(_claims(hd=None))) == (None, "hd_mismatch")


def test_a_consumer_card_refuses_a_workspace_token():
    assert _verify(K.sign(_claims(hd="example.com")), hd=None) == (None, "hd_mismatch")
    assert _verify(K.sign(_claims(hd=None)), hd=None)[1] is None


@pytest.mark.parametrize("tok", ["", "a.b", "a.b.c.d", "x" * 20000, None, "!!.??.##"])
def test_garbage_is_refused(tok):
    assert _verify(tok) == (None, "identity_mismatch")
