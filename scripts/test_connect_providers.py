"""One-button Connect: the provider registry and the install config (scripts/connect_providers.py).

Fenced: a scratch data dir and HOME. The OAuth client is written into the scratch secret store the way the secure
form would, and read back by reference.
"""
import json
import os
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import connect_providers as cp  # noqa: E402
import secret_store as ss  # noqa: E402
from connect_store import ConnectError  # noqa: E402

BASE = "https://gateway.example.org"
CLIENT_ID = "client-id-example.apps.example.com"
CLIENT_SECRET = "SENTINEL-client-secret-3c9e"  # pragma: allowlist secret


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCHESTRA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("ORCH_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for k in ("ORCHESTRA_CONNECT_BASE_URL", "ORCHESTRA_CONNECT_CLIENT_SEAT", "ORCHESTRA_CONNECT_DASHBOARD_ORIGIN"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "data" / "state").mkdir(parents=True)
    return {"tmp": tmp_path, "state": tmp_path / "data" / "state"}


def _config(env, **kw):
    (env["state"] / "connect.json").write_text(json.dumps(kw))


def _client(seat="orchestra-connect", name="GOOGLE_CLIENT_A", cid=CLIENT_ID, secret=CLIENT_SECRET):
    d = ss.seat_dir(seat)
    ss._write_private(d / f"{name}_CLIENT_ID", cid.encode())
    ss._write_private(d / f"{name}_CLIENT_SECRET", secret.encode())


def test_google_is_registered_and_an_unknown_provider_is_refused(env):
    assert cp.get("google").token_url == "https://oauth2.googleapis.com/token"
    for bad in ("github", "episodes", None, "../x"):
        with pytest.raises(ConnectError):
            cp.get(bad)


def test_scopes_map_to_the_provider_strings_with_identity_first(env):
    g = cp.get("google")
    assert cp.scope_strings(g, ["gmail.readonly"]) == ["openid", "email",
                                                      "https://www.googleapis.com/auth/gmail.readonly"]
    with pytest.raises(ConnectError):
        cp.scope_strings(g, ["gmail.modify"])
    with pytest.raises(ConnectError):
        cp.scope_strings(g, [])
    assert cp.scopes_words(g, ["gmail.readonly"]) == "read your Gmail"


def test_a_grant_missing_an_asked_scope_is_reported(env):
    g = cp.get("google")
    full = "openid https://www.googleapis.com/auth/userinfo.email https://www.googleapis.com/auth/gmail.readonly"
    assert cp.missing_scopes(g, ["gmail.readonly"], full) == []
    assert cp.missing_scopes(g, ["gmail.readonly"], "openid email") == ["gmail.readonly"]
    assert cp.missing_scopes(g, ["gmail.readonly"], "") == ["openid", "email", "gmail.readonly"]


@pytest.mark.parametrize("bad", ["http://gateway.example.org", "https://gateway.example.org/x", "https://10.0.0.1",
                                 "https://u@gateway.example.org", "https://gateway.example.org?x=1", "", None])
def test_a_bad_base_url_is_not_configured(env, bad):
    with pytest.raises(ConnectError) as e:
        cp.check_base_url(bad)
    assert e.value.code == "not_configured"


def test_base_url_comes_from_the_config_file_and_the_env_wins(env, monkeypatch):
    with pytest.raises(ConnectError):
        cp.base_url()
    _config(env, base_url=BASE + "/")
    assert cp.base_url() == BASE
    assert cp.redirect_uri(cp.get("google")) == BASE + "/connect/google/callback"
    monkeypatch.setenv("ORCHESTRA_CONNECT_BASE_URL", "https://other.example.org:8443")
    assert cp.redirect_uri(cp.get("google")) == "https://other.example.org:8443/connect/google/callback"


def test_the_client_is_read_by_reference_from_the_secret_store(env):
    g = cp.get("google")
    with pytest.raises(ConnectError) as e:
        cp.client_credentials(g, "GOOGLE_CLIENT_A")
    assert e.value.code == "client_missing" and CLIENT_SECRET not in e.value.detail
    _client()
    assert cp.client_credentials(g, "GOOGLE_CLIENT_A") == (CLIENT_ID, CLIENT_SECRET)


def test_the_client_seat_is_the_configured_one_only(env, monkeypatch):
    _client(seat="seat-other")
    with pytest.raises(ConnectError):
        cp.client_credentials(cp.get("google"), "GOOGLE_CLIENT_A")
    monkeypatch.setenv("ORCHESTRA_CONNECT_CLIENT_SEAT", "seat-other")
    assert cp.client_credentials(cp.get("google"), "GOOGLE_CLIENT_A")[0] == CLIENT_ID


def test_the_authorize_url_carries_pkce_nonce_offline_consent_and_the_exact_redirect(env):
    _config(env, base_url=BASE)
    url = cp.authorize_url(cp.get("google"), client_id=CLIENT_ID, state="S" * 43, challenge="C" * 43,
                           nonce="N" * 43, scopes=["gmail.readonly"], login_hint="reader@example.com",
                           hd="example.com")
    p = urlsplit(url)
    q = {k: v[0] for k, v in parse_qs(p.query).items()}
    assert f"{p.scheme}://{p.netloc}{p.path}" == "https://accounts.google.com/o/oauth2/v2/auth"
    assert q["redirect_uri"] == BASE + "/connect/google/callback"
    assert q["response_type"] == "code" and q["code_challenge_method"] == "S256"
    assert q["code_challenge"] == "C" * 43 and q["nonce"] == "N" * 43 and q["state"] == "S" * 43
    assert q["access_type"] == "offline" and q["prompt"] == "consent" and q["include_granted_scopes"] == "false"
    assert q["login_hint"] == "reader@example.com" and q["hd"] == "example.com"
    assert q["scope"].split() == ["openid", "email", "https://www.googleapis.com/auth/gmail.readonly"]
    assert "client_secret" not in q and CLIENT_SECRET not in url


def test_no_client_is_shipped_in_code(env):
    """A public install brings its own client: the registry carries endpoints only."""
    src = open(cp.__file__, encoding="utf-8").read()
    assert ".apps.googleusercontent.com" not in src and "client_secret=" not in src
