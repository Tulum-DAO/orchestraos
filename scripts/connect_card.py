#!/usr/bin/env python3
"""One-button Connect: the `connect` card (contract/notes/connect.md).

A card of kind `connect` asks the operator to sign in to a provider so a seat gets a refresh token by reference. Its
spec rides in the card's `menu` JSON as menu.connect:

  {provider, name, scopes, scopes_words, seat, expires_at, account, hd, client}

  provider      a connect_providers entry ("google")
  name          the secret-store NAME the refresh token lands under (<seat>/<NAME>, kind oauth_refresh)
  scopes        the provider's short scope names the card asks for (["gmail.readonly"])
  scopes_words  the same in plain words, for the card ("read your Gmail")
  seat          the asking seat (== the card's from_agent); it is resumed when the token is stored
  expires_at    ISO time; the card is withdrawn after it
  account       the ONE account the sign-in must be (the id_token's email), never served to a client
  hd            the Workspace domain the id_token's hd must equal; null = a consumer account (no hd at all)
  client        the OAuth client NAME in the secret store (connect_providers.client_credentials)

A client is served only {provider, name, scopes_words, seat, expires_at} (SERVED_KEYS), and only when it sends the
`connect` capability. The card is answered only by secret_store.store_connected, never by a tap.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import secret_store as ss  # noqa: E402

KIND = "connect"
SERVED_KEYS = ("provider", "name", "scopes_words", "seat", "expires_at")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
DOMAIN_RE = re.compile(r"^(?=.{3,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")
SCOPE_RE = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")


def _menu(row: dict) -> dict | None:
    raw = row.get("menu")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except (TypeError, ValueError):
            return None
    return raw if isinstance(raw, dict) else None


def spec_of(row: dict | None) -> dict | None:
    """The checked spec of a connect card, or None (any other card, or a hand-written row that fails a check: it is
    never served and never starts a sign-in)."""
    if not isinstance(row, dict) or row.get("kind") != KIND:
        return None
    menu = _menu(row)
    spec = menu.get("connect") if isinstance(menu, dict) else None
    if not isinstance(spec, dict):
        return None
    import connect_providers as cp
    provider, name, seat = spec.get("provider"), spec.get("name"), spec.get("seat")
    scopes, account, hd, client = spec.get("scopes"), spec.get("account"), spec.get("hd"), spec.get("client")
    if not (isinstance(provider, str) and provider in cp.PROVIDERS):
        return None
    if not (isinstance(name, str) and ss.NAME_RE.match(name) and isinstance(seat, str) and ss.SEAT_RE.match(seat)
            and seat == row.get("from_agent")):
        return None
    if not (isinstance(scopes, list) and scopes and all(isinstance(s, str) and s in cp.PROVIDERS[provider].scopes
                                                        for s in scopes)):
        return None
    if not (isinstance(account, str) and EMAIL_RE.match(account)):
        return None
    if hd is not None and not (isinstance(hd, str) and DOMAIN_RE.match(hd)):
        return None
    if not (isinstance(client, str) and ss.NAME_RE.match(client)):
        return None
    try:
        exp = datetime.fromisoformat(spec.get("expires_at"))
        if exp.tzinfo is None:
            return None
    except (TypeError, ValueError):
        return None
    words = spec.get("scopes_words")
    return {"provider": provider, "name": name, "seat": seat, "scopes": list(scopes), "account": account.lower(),
            "hd": hd, "client": client, "expires_at": exp.isoformat(),
            "scopes_words": words if isinstance(words, str) else ""}


def expired(spec: dict, now: datetime | None = None) -> bool:
    return (now or datetime.now(timezone.utc)) > datetime.fromisoformat(spec["expires_at"])


def mask_account(email) -> str | None:
    """r•••@example.com: enough to recognise an account, not to harvest it."""
    if not isinstance(email, str) or "@" not in email:
        return None
    local, _, domain = email.partition("@")
    return (local[:1] or "?") + "•••@" + domain
