#!/usr/bin/env python3
"""One-button Connect: the id_token check at the callback (contract/notes/connect.md).

We ask for `openid email`, so the token response carries an id_token. It is trusted only after every check here
passes, in this order:

  signature        RS256 only (the header's alg must say so; `none` and HMAC algs are refused), against the key
                   the provider's JWKS publishes under the header's kid. Verified with the `cryptography` package.
  iss              one of the provider's issuers
  aud              our client id (a list aud must hold it and azp must be it)
  exp              not past (a 30 s clock allowance)
  nonce            the episode's nonce, compared in constant time
  email_verified   true
  -> identity_mismatch when any of the above fails

  email            the card's expected account (case-insensitive)          -> account_mismatch
  hd               the card's expected Workspace domain; a card with none
                   (a consumer account) refuses a token that carries one    -> hd_mismatch

The JWKS is cached JWKS_TTL_S; an unknown kid refetches it at most once per REFETCH_MIN_S (a key rotation). The
fetcher is injected (connect_flow.JWKS_FETCH), so tests never touch the network. Nothing from the token is logged.
"""
from __future__ import annotations

import base64
import hmac
import json
import threading
import time

JWKS_TTL_S = 3600
REFETCH_MIN_S = 60
EXP_LEEWAY_S = 30
MAX_TOKEN_BYTES = 16384

_CACHE: dict = {}                  # jwks url -> {"at": fetched, "keys": {kid: jwk}}
_LOCK = threading.Lock()


def _b64d(s: str) -> bytes:
    if not isinstance(s, str) or not s or any(c not in
                                              "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"  # pragma: allowlist secret
                                              for c in s):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _public_key(jwk: dict):
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
    if jwk.get("kty") != "RSA" or jwk.get("alg", "RS256") != "RS256" or jwk.get("use", "sig") != "sig":
        raise ValueError("not an RS256 signing key")
    n = int.from_bytes(_b64d(jwk["n"]), "big")
    e = int.from_bytes(_b64d(jwk["e"]), "big")
    if n.bit_length() < 2048:
        raise ValueError("key too short")
    return RSAPublicNumbers(e, n).public_key()


def _keys(url: str, fetch, now: float, kid: str) -> dict:
    with _LOCK:
        ent = _CACHE.get(url)
        fresh = ent is not None and now - ent["at"] < JWKS_TTL_S
        if fresh and (kid in ent["keys"] or now - ent["at"] < REFETCH_MIN_S):
            return ent["keys"]
        doc = fetch(url)
        keys = {}
        for k in (doc.get("keys") if isinstance(doc, dict) else None) or []:
            if isinstance(k, dict) and isinstance(k.get("kid"), str):
                keys[k["kid"]] = k
        _CACHE[url] = {"at": now, "keys": keys}
        return keys


def verify(token, *, provider, client_id: str, nonce: str, account: str, hd: str | None, fetch,
           now: float | None = None) -> tuple[dict | None, str | None]:
    """(claims, None) when every check passes, else (None, identity_mismatch | account_mismatch | hd_mismatch)."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    now = time.time() if now is None else now
    bad = (None, "identity_mismatch")
    if not isinstance(token, str) or len(token) > MAX_TOKEN_BYTES or token.count(".") != 2:
        return bad
    h64, c64, s64 = token.split(".")
    try:
        header = json.loads(_b64d(h64))
        claims = json.loads(_b64d(c64))
        sig = _b64d(s64)
    except (ValueError, UnicodeDecodeError):
        return bad
    if not isinstance(header, dict) or not isinstance(claims, dict):
        return bad
    if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str) or "crit" in header:
        return bad
    try:
        jwk = _keys(provider.jwks_url, fetch, now, header["kid"]).get(header["kid"])
        if jwk is None:
            return bad
        _public_key(jwk).verify(sig, (h64 + "." + c64).encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        return bad
    except Exception:  # noqa: BLE001 - an unreachable or malformed JWKS verifies nothing
        return bad
    if claims.get("iss") not in provider.issuers:
        return bad
    aud = claims.get("aud")
    if isinstance(aud, list):
        if client_id not in aud or claims.get("azp") != client_id:
            return bad
    elif aud != client_id:
        return bad
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or now > exp + EXP_LEEWAY_S:
        return bad
    got_nonce = claims.get("nonce")
    if not (isinstance(got_nonce, str) and isinstance(nonce, str) and nonce
            and len(got_nonce) == len(nonce) and hmac.compare_digest(got_nonce, nonce)):
        return bad
    if claims.get("email_verified") not in (True, "true"):
        return bad
    email = claims.get("email")
    if not (isinstance(email, str) and isinstance(account, str) and email.strip().lower() == account.strip().lower()):
        return None, "account_mismatch"
    got_hd = claims.get("hd")
    if hd is None:
        if got_hd not in (None, ""):
            return None, "hd_mismatch"
    elif not (isinstance(got_hd, str) and got_hd.lower() == hd.lower()):
        return None, "hd_mismatch"
    return claims, None
