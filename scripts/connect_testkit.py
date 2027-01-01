"""Shared test kit for the Connect tests (not a test module itself).

fenced(monkeypatch, tmp_path): a scratch ORCHESTRA_DIR, HOME and approvals db (APPROVAL_DB_PATH, APPROVAL_DDL_ARMED
all), NTFY_TOKEN_FILE pointing at a missing file, TMUX/TMUX_PANE unset, a Connect config (base_url on example.org),
an owner login, an OAuth client in the scratch secret store, and a FakeGoogle injected as connect_flow.HTTP_POST and
JWKS_FETCH. The real network functions are replaced by ones that fail the test, so nothing can reach the network.

Every identifier here is visibly synthetic (example.com / example.org hosts, seat-a, apr_... ids).
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

BASE = "https://gateway.example.org"
OWNER = "owner@example.org"
SEAT = "seat-a"
CLIENT_SEAT = "orchestra-connect"
CLIENT_NAME = "GOOGLE_CLIENT_A"
CLIENT_ID = "client-id-example.apps.example.com"
ACCOUNT = "reader@example.com"
HD = "example.com"
TOKEN_NAME = "GMAIL_TOKEN_A"
#: The values that must never reach an audit line, a log, stdout/stderr, a response or the approvals db.
SENTINEL_SECRET = "SENTINEL-client-secret-9d41"  # pragma: allowlist secret
SENTINEL_REFRESH = "SENTINEL-refresh-token-5a77"
SENTINEL_ACCESS = "SENTINEL-access-token-2e18"
SENTINEL_CODE = "SENTINEL-auth-code-7b02"
GMAIL = "https://www.googleapis.com/auth/gmail.readonly"

_KEY = {}


def rsa_key(kid="kid-test-1"):
    if kid not in _KEY:
        from cryptography.hazmat.primitives.asymmetric import rsa
        _KEY[kid] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return _KEY[kid]


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _int_b64(n: int) -> str:
    return _b64(n.to_bytes((n.bit_length() + 7) // 8, "big"))


def jwk(kid="kid-test-1") -> dict:
    pub = rsa_key(kid).public_key().public_numbers()
    return {"kty": "RSA", "alg": "RS256", "use": "sig", "kid": kid, "n": _int_b64(pub.n), "e": _int_b64(pub.e)}


def sign(claims: dict, kid="kid-test-1", alg="RS256", key_kid=None) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    header = {"alg": alg, "kid": kid, "typ": "JWT"}
    si = _b64(json.dumps(header).encode()) + "." + _b64(json.dumps(claims).encode())
    sig = rsa_key(key_kid or kid).sign(si.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return si + "." + _b64(sig)


class FakeGoogle:
    """The token endpoint and the JWKS, in process. `claims` overrides the id_token claims; `scope` the granted
    scopes; `refresh` the refresh token (None = none returned); `status` the token endpoint's HTTP status."""

    def __init__(self):
        self.posts = []
        self.jwks_calls = 0
        self.claims = {}
        self.scope = f"openid https://www.googleapis.com/auth/userinfo.email {GMAIL}"
        self.refresh = SENTINEL_REFRESH
        self.status = 200
        self.kid = "kid-test-1"
        self.sign_kid = None
        self.refresh_answer = None       # (status, body) for grant_type=refresh_token
        self.on_refresh = None           # called with the form before a refresh is answered (a slow or racing one)
        self.revoke_status = 200
        self.revoke_answers = {}          # token -> (status, body) for the revoke endpoint (default revoke_status, {})

    def nonce_of(self, auth_url: str) -> str:
        from urllib.parse import parse_qs, urlsplit
        return parse_qs(urlsplit(auth_url).query)["nonce"][0]

    def id_token(self, episode_nonce: str, **over) -> str:
        now = int(time.time())
        claims = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "1000000001", "email": ACCOUNT,
                  "email_verified": True, "hd": HD, "iat": now, "exp": now + 3600, "nonce": episode_nonce}
        claims.update(over)
        claims = {k: v for k, v in claims.items() if v is not None}
        return sign(claims, kid=self.kid, key_kid=self.sign_kid)

    def http_post(self, url, form, timeout=15.0):
        self.posts.append((url, dict(form)))
        if url.endswith("/revoke"):
            return self.revoke_answers.get(form.get("token"), (self.revoke_status, {}))
        if form.get("grant_type") == "refresh_token":
            if self.on_refresh is not None:
                got = self.on_refresh(form)
                if got is not None:
                    return got
            if self.refresh_answer is not None:
                return self.refresh_answer
            return 200, {"access_token": SENTINEL_ACCESS, "expires_in": 3599, "token_type": "Bearer",
                         "scope": self.scope}
        if self.status != 200:
            return self.status, {"error": "invalid_grant"}
        body = {"access_token": SENTINEL_ACCESS, "expires_in": 3599, "token_type": "Bearer", "scope": self.scope,
                "id_token": self.id_token(self.pending_nonce, **self.claims)}
        if self.refresh is not None:
            body["refresh_token"] = self.refresh
        return 200, body

    def jwks(self, url, timeout=15.0):
        self.jwks_calls += 1
        return {"keys": [jwk("kid-test-1")]}


def _no_network(*a, **k):
    raise AssertionError("a Connect test reached the real network function")


def fenced(monkeypatch, tmp_path) -> dict:
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    db = data / "state" / "tasks.db"
    monkeypatch.setenv("ORCHESTRA_DIR", str(data))
    monkeypatch.delenv("ORCH_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("APPROVAL_DB_PATH", str(db))
    monkeypatch.setenv("APPROVAL_DDL_ARMED", "all")
    monkeypatch.setenv("NTFY_TOKEN_FILE", str(tmp_path / "no-such-token"))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setenv("ORCHESTRA_CONNECT_BASE_URL", BASE)
    monkeypatch.delenv("ORCHESTRA_CONNECT_CLIENT_SEAT", raising=False)
    monkeypatch.delenv("ORCHESTRA_CONNECT_DASHBOARD_ORIGIN", raising=False)
    monkeypatch.setenv("ORCHESTRA_TAILSCALE_USERS", f"{OWNER} admin\nguest@example.org member")
    from approval_schema import ApprovalStore
    import connect_flow as cf
    import secret_store as ss
    store = ApprovalStore(db_path=str(db))
    store.migrate()
    d = ss.seat_dir(CLIENT_SEAT)
    ss._write_private(d / f"{CLIENT_NAME}_CLIENT_ID", CLIENT_ID.encode())
    ss._write_private(d / f"{CLIENT_NAME}_CLIENT_SECRET", SENTINEL_SECRET.encode())
    g = FakeGoogle()
    monkeypatch.setattr(cf, "_urllib_post", _no_network)
    monkeypatch.setattr(cf, "_urllib_get_json", _no_network)
    monkeypatch.setattr(cf, "HTTP_POST", g.http_post)
    monkeypatch.setattr(cf, "JWKS_FETCH", g.jwks)
    try:
        import connect_idtoken
        monkeypatch.setattr(connect_idtoken, "_CACHE", {})
    except ImportError:
        pass
    resumed = []
    monkeypatch.setattr(cf, "_resume", lambda card_id, store=None: resumed.append(card_id), raising=False)
    return {"store": store, "db": db, "root": data / "state" / "secrets", "google": g, "tmp": tmp_path,
            "resumed": resumed, "data": data}


def card(store, *, seat=SEAT, name=TOKEN_NAME, provider="google", scopes=("gmail.readonly",), account=ACCOUNT,
         hd=HD, client=CLIENT_NAME, expires_in_s=24 * 3600, words="read your Gmail") -> str:
    """A connect card written straight into the scratch store (the CLI's shape)."""
    import secrets as _s
    from datetime import datetime, timedelta, timezone
    exp = (datetime.now(timezone.utc) + timedelta(seconds=expires_in_s)).isoformat()
    spec = {"provider": provider, "name": name, "scopes": list(scopes), "scopes_words": words, "seat": seat,
            "expires_at": exp, "account": account, "hd": hd, "client": client}
    return store.create(from_agent=seat, question="Connect Google", worker_kind="pane",
                        op_key=f"connect:{seat}:{name}:{_s.token_hex(4)}", options=["Connect"],
                        summary="Connect Google", kind="connect", menu={"connect": spec}, feature="connect")


def secret_values():
    return (SENTINEL_SECRET, SENTINEL_REFRESH, SENTINEL_ACCESS, SENTINEL_CODE)
