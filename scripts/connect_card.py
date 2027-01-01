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

A client is served only {provider, name, scopes_words, seat, expires_at} (SERVED_KEYS) plus account_masked (served()),
and only when it sends the `connect` capability; any other client gets read_only_menu() and the plain link. The card is answered only by secret_store.store_connected, never by a tap.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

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


def served(spec: dict) -> dict:
    """What a connect-capable client gets as menu.connect: SERVED_KEYS plus the masked account. Never the account
    itself, the domain or the client NAME."""
    out = {k: spec[k] for k in SERVED_KEYS}
    out["account_masked"] = mask_account(spec.get("account"))
    return out


READ_ONLY_NOTICE = "Connect: open the link on a device on your tailnet, or update the app."


def read_only_menu() -> dict:
    return {"read_only": True, "fail_safe": True, "options": [], "notice": READ_ONLY_NOTICE}


def expired(spec: dict, now: datetime | None = None) -> bool:
    return (now or datetime.now(timezone.utc)) > datetime.fromisoformat(spec["expires_at"])


def mask_account(email) -> str | None:
    """r•••@example.com: enough to recognise an account, not to harvest it."""
    if not isinstance(email, str) or "@" not in email:
        return None
    local, _, domain = email.partition("@")
    return (local[:1] or "?") + "•••@" + domain


# ----------------------------------------------------------------------------------------------- request

CARD_TTL = timedelta(hours=24)


class CardError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code, self.detail = code, detail


def request(seat: str, provider: str, name: str, scopes: list, account: str, hd: str | None,
            client: str | None = None, store=None, now: datetime | None = None, label: str | None = None) -> str:
    """File (or give back) the connect card for seat + NAME. One open card per seat and NAME: asking again with the
    same provider, scopes, account, domain and client gives the open card; anything else withdraws it and files a
    new one. The card's link is the plain ?card= start (card_link kind connect), merged into evidence.link."""
    import secrets as _s
    import card_link
    import connect_providers as cp
    from connect_store import ConnectError
    if not ss.SEAT_RE.match(seat or ""):
        raise CardError("bad_seat")
    if not ss.NAME_RE.match(name or ""):
        raise CardError("bad_name", "NAME is UPPER_SNAKE, 2-64 characters")
    try:
        prov = cp.get(provider)
        cp.scope_strings(prov, list(scopes or []))
        cp.base_url()
    except ConnectError as e:
        raise CardError(e.code, e.detail)
    if len(set(scopes)) != len(scopes) or not all(SCOPE_RE.match(x) for x in scopes):
        raise CardError("bad_scopes")
    if not (isinstance(account, str) and EMAIL_RE.match(account)):
        raise CardError("bad_account", "the one account the sign-in must be: name@domain")
    account = account.lower()
    if hd is not None:
        hd = hd.lower()
        if not DOMAIN_RE.match(hd):
            raise CardError("bad_hd", "a domain name like example.com")
    client = client or cp.default_client_name(prov)
    if not (isinstance(client, str) and ss.NAME_RE.match(client)):
        raise CardError("bad_client", "name the OAuth client NAME (--client), or set providers."
                        f"{prov.id}.client_name in state/connect.json")
    now = now or datetime.now(timezone.utc)
    expires = now + CARD_TTL
    words = cp.scopes_words(prov, list(scopes))
    spec = {"provider": prov.id, "name": name, "scopes": list(scopes), "scopes_words": words, "seat": seat,
            "expires_at": expires.isoformat(), "account": account, "hd": hd, "client": client}
    store = store or ss._store()
    base = f"connect:{seat}:{name}"
    esc = base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    c = store._conn()
    try:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM approval_requests WHERE kind=? AND status='pending' AND from_agent=? "
            "AND op_key LIKE ? ESCAPE '\\' ORDER BY created_at DESC", [KIND, seat, esc + ":%"]).fetchall()]
    finally:
        c.close()
    same = ("provider", "scopes", "account", "hd", "client")
    for old in rows:
        was = spec_of(old)
        live = was is not None and not expired(was, now)
        if live and all(was[k] == spec[k] for k in same):
            return old["id"]
        store.retire(old["id"], seat, "expired without a connection" if not live
                     else "replaced by a new ask for the same name")
    masked = mask_account(account)
    rid = store.create(
        from_agent=seat, question=(label or f"Connect {prov.label}: {words}").strip()[:200], worker_kind="pane",
        op_key=f"{base}:{_s.token_hex(4)}", options=["Connect"],
        summary=(f"{seat} asks to {words} as {masked}" + (f" ({hd})" if hd else "") + f". Stored as {name} on the "
                 f"server; the sign-in happens with {prov.label} and the token never reaches the chat. Open until "
                 f"{expires.strftime('%Y-%m-%d %H:%M')} UTC."),
        kind=KIND, menu={"connect": spec}, feature="connect")
    try:
        link = card_link.validate(cp.start_url_for_card(prov, rid), f"Connect {prov.label}", kind="connect",
                                  provider=prov.id)
        store.merge_evidence(rid, "link", link)
    except Exception as e:  # noqa: BLE001 - a capable client starts from the card id; the link is the fallback
        print(f"[connect_card] no link on {rid}: {type(e).__name__}", file=sys.stderr)
    return rid


def sweep(store=None, now: datetime | None = None) -> list:
    """Withdraw pending connect cards past their expiry."""
    store = store or ss._store()
    now = now or datetime.now(timezone.utc)
    c = store._conn()
    try:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM approval_requests WHERE kind=? AND status='pending'", [KIND]).fetchall()]
    finally:
        c.close()
    out = []
    for row in rows:
        spec = spec_of(row)
        if spec is None or expired(spec, now):
            ok, _ = store.retire(row["id"], row.get("from_agent"), "expired without a connection: ask again if it "
                                 "is still needed")
            if ok:
                out.append(row["id"])
    return out
