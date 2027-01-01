#!/usr/bin/env python3
"""One-button Connect: the provider registry and the install's Connect config (contract/notes/connect.md).

A provider entry is code: its endpoints, its id_token issuers and the scopes a card may ask for. The OAuth CLIENT is
not code. Each install brings its own (an Internal Web client per Workspace org, or a Personal one for a consumer
account) and enters it once through the secure form:

  secret_request.py --from orchestra-connect --name GOOGLE_CLIENT_A --kind api_key --fields client_id,client_secret

so it lives in the secret store as <client_seat>/GOOGLE_CLIENT_A_CLIENT_ID and _CLIENT_SECRET. A Connect card names
that client by its NAME (connect_request.py --client GOOGLE_CLIENT_A) and the gateway reads it BY REFERENCE, in
process, when it needs it. It is never in argv, an environment variable, a card, a log or this file.

The install config, <data_dir>/state/connect.json (every key optional; an environment variable wins):

  base_url          ORCHESTRA_CONNECT_BASE_URL     https://<gateway host>[:port], the origin the provider redirects
                                                   to: the callback is <base_url>/connect/<provider>/callback and must
                                                   be registered on the client exactly. No Connect without it.
  client_seat       ORCHESTRA_CONNECT_CLIENT_SEAT  the secret-store seat that holds the clients (orchestra-connect)
  dashboard_origin  ORCHESTRA_CONNECT_DASHBOARD_ORIGIN  the web dashboard's origin, the only target of the callback
                                                   page's postMessage (none: no postMessage)
  providers.<id>.client_name                       the client NAME a card uses when it names none
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import secret_store as ss  # noqa: E402
from connect_store import ConnectError  # noqa: E402

PROVIDER_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
DEFAULT_CLIENT_SEAT = "orchestra-connect"
#: Path segments under /connect/ that are routes, never a provider id.
RESERVED = ("episodes",)


@dataclass(frozen=True)
class Provider:
    id: str
    label: str                       # "Google": the words a card and a page use
    auth_url: str
    token_url: str
    revoke_url: str
    jwks_url: str
    issuers: tuple
    identity_scopes: tuple           # asked for on every authorize (openid email): the callback checks the account
    scopes: dict = field(default_factory=dict)        # short name -> the provider's scope string
    scope_words: dict = field(default_factory=dict)   # short name -> plain words for the card
    #: a granted identity scope can come back under another name (Google answers `email` as userinfo.email)
    granted_aliases: dict = field(default_factory=dict)
    #: extra authorize parameters, always sent
    auth_params: tuple = ()


GOOGLE = Provider(
    id="google", label="Google",
    auth_url="https://accounts.google.com/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    revoke_url="https://oauth2.googleapis.com/revoke",
    jwks_url="https://www.googleapis.com/oauth2/v3/certs",
    issuers=("https://accounts.google.com", "accounts.google.com"),
    identity_scopes=("openid", "email"),
    scopes={"gmail.readonly": "https://www.googleapis.com/auth/gmail.readonly",
            "calendar.readonly": "https://www.googleapis.com/auth/calendar.readonly",
            "drive.readonly": "https://www.googleapis.com/auth/drive.readonly"},
    scope_words={"gmail.readonly": "read your Gmail",
                 "calendar.readonly": "read your calendar",
                 "drive.readonly": "read your Drive files"},
    granted_aliases={"email": ("email", "https://www.googleapis.com/auth/userinfo.email"),
                     "openid": ("openid",)},
    # offline + consent: a refresh token always comes back. include_granted_scopes=false: the grant is exactly what
    # this card asked for, never an older grant folded in.
    auth_params=(("access_type", "offline"), ("prompt", "consent"), ("include_granted_scopes", "false")),
)

PROVIDERS = {GOOGLE.id: GOOGLE}
assert not set(PROVIDERS) & set(RESERVED)


def get(provider_id) -> Provider:
    if not isinstance(provider_id, str) or provider_id not in PROVIDERS:
        raise ConnectError(404, "unknown_provider")
    return PROVIDERS[provider_id]


def scope_strings(provider: Provider, short: list) -> list:
    """The provider's scope strings for a card's short names, identity scopes first. ConnectError for an unknown one."""
    bad = [s for s in short if s not in provider.scopes]
    if bad or not short:
        raise ConnectError(400, "bad_scopes", "one or more of " + ",".join(sorted(provider.scopes)))
    return list(provider.identity_scopes) + [provider.scopes[s] for s in short]


def scopes_words(provider: Provider, short: list) -> str:
    words = [provider.scope_words.get(s, s) for s in short]
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def missing_scopes(provider: Provider, short: list, granted) -> list:
    """The asked-for short scopes a token response did NOT grant (granular consent can untick one). `granted` is
    the response's space-separated `scope`. An identity scope counts under any of its aliases."""
    got = set(str(granted or "").split())
    out = []
    for ident in provider.identity_scopes:
        if not got & set(provider.granted_aliases.get(ident, (ident,))):
            out.append(ident)
    for s in short:
        if provider.scopes[s] not in got:
            out.append(s)
    return out


# ------------------------------------------------------------------------------------------------- config

def _config_file() -> Path:
    from orchestra_cli.settings import data_dir
    return Path(data_dir()) / "state" / "connect.json"


def _file_config() -> dict:
    try:
        raw = json.loads(_config_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def check_base_url(v) -> str:
    """https://host[:port] with nothing after it (a trailing / is dropped). ConnectError otherwise. The provider's
    redirect rules: https, a host name (never a raw IP), no user@, and the registered URI must match exactly."""
    if not isinstance(v, str) or not v.strip():
        raise ConnectError(503, "not_configured", "set base_url in state/connect.json or ORCHESTRA_CONNECT_BASE_URL")
    v = v.strip().rstrip("/")
    try:
        p = urlsplit(v)
        host = (p.hostname or "").lower()
        p.port
    except ValueError:
        raise ConnectError(503, "not_configured", "base_url does not parse")
    if p.scheme != "https" or not host or not v.isascii() or "@" in p.netloc or p.path or p.query or p.fragment \
            or any(ch.isspace() for ch in v) or "\\" in v:
        raise ConnectError(503, "not_configured", "base_url is https://<host>[:port] and nothing else")
    try:
        ipaddress.ip_address(host.strip("[]"))
        raise ConnectError(503, "not_configured", "base_url needs a host name, not an IP address")
    except ValueError:
        pass
    return v


def config() -> dict:
    """{base_url (checked, or None), client_seat, dashboard_origin (or None), providers}."""
    f = _file_config()
    raw_base = os.environ.get("ORCHESTRA_CONNECT_BASE_URL") or f.get("base_url")
    try:
        base = check_base_url(raw_base)
    except ConnectError:
        base = None
    seat = os.environ.get("ORCHESTRA_CONNECT_CLIENT_SEAT") or f.get("client_seat") or DEFAULT_CLIENT_SEAT
    if not isinstance(seat, str) or not ss.SEAT_RE.match(seat):
        seat = DEFAULT_CLIENT_SEAT
    origin = os.environ.get("ORCHESTRA_CONNECT_DASHBOARD_ORIGIN") or f.get("dashboard_origin")
    try:
        origin = check_origin(origin) if origin else None
    except ConnectError:
        origin = None
    provs = f.get("providers") if isinstance(f.get("providers"), dict) else {}
    return {"base_url": base, "client_seat": seat, "dashboard_origin": origin, "providers": provs}


def check_origin(v) -> str:
    """An http(s) origin: scheme://host[:port], nothing after it. http only for localhost."""
    if not isinstance(v, str):
        raise ConnectError(400, "bad_origin")
    v = v.strip().rstrip("/")
    try:
        p = urlsplit(v)
        host = (p.hostname or "").lower()
        p.port
    except ValueError:
        raise ConnectError(400, "bad_origin")
    if p.scheme not in ("https", "http") or not host or p.path or p.query or p.fragment or "@" in p.netloc \
            or not v.isascii() or (p.scheme == "http" and host not in ("localhost", "127.0.0.1", "::1")):
        raise ConnectError(400, "bad_origin")
    return v


def base_url() -> str:
    b = config()["base_url"]
    if not b:
        raise ConnectError(503, "not_configured", "set base_url in state/connect.json or ORCHESTRA_CONNECT_BASE_URL")
    return b


def redirect_uri(provider: Provider) -> str:
    """The ONE registered callback: exact, including the port."""
    return f"{base_url()}/connect/{provider.id}/callback"


def start_url_for_card(provider: Provider, card_id: str) -> str:
    """The plain link a card carries (the tailnet-identity start): an old client opens it in a system browser."""
    from urllib.parse import quote
    return f"{base_url()}/connect/{provider.id}/start?card={quote(card_id, safe='')}"


def launch_url(provider: Provider, launch: str) -> str:
    return f"{base_url()}/connect/{provider.id}/start?" + urlencode({"t": launch})


def default_client_name(provider: Provider) -> str | None:
    entry = config()["providers"].get(provider.id)
    name = entry.get("client_name") if isinstance(entry, dict) else None
    return name if isinstance(name, str) and ss.NAME_RE.match(name) else None


def client_credentials(provider: Provider, client_name: str, reader=None) -> tuple[str, str]:
    """(client_id, client_secret) read BY REFERENCE from the secret store: <client_seat>/<NAME>_CLIENT_ID and
    _CLIENT_SECRET. ConnectError client_missing when either is absent, with the way to add it. `reader(seat, name,
    field)` defaults to secret_store.read (which takes the store lock): a caller that already holds the lock passes
    secret_store._read_nolock."""
    if not isinstance(client_name, str) or not ss.NAME_RE.match(client_name):
        raise ConnectError(503, "client_missing", "the card names no OAuth client")
    seat = config()["client_seat"]
    read = reader or ss.read
    try:
        cid = read(seat, client_name, field="client_id")
        secret = read(seat, client_name, field="client_secret")
    except ss.SecretError:
        raise ConnectError(503, "client_missing",
                           f"add this install's own {provider.label} OAuth client: secret_request.py --from {seat} "
                           f"--name {client_name} --kind api_key --fields client_id,client_secret") from None
    cid, secret = cid.strip(), secret.strip()
    if not cid or not secret:
        raise ConnectError(503, "client_missing", "the stored OAuth client is empty")
    return cid, secret


def authorize_url(provider: Provider, *, client_id: str, state: str, challenge: str, nonce: str, scopes: list,
                  login_hint: str | None = None, hd: str | None = None) -> str:
    """The provider's authorize URL: code flow, PKCE S256, the OIDC nonce, exact redirect. login_hint and hd are
    hints only: the callback checks the account and the domain on the id_token."""
    params = [("client_id", client_id), ("redirect_uri", redirect_uri(provider)), ("response_type", "code"),
              ("scope", " ".join(scope_strings(provider, scopes))), ("state", state),
              ("code_challenge", challenge), ("code_challenge_method", "S256"), ("nonce", nonce)]
    params += list(provider.auth_params)
    if login_hint:
        params.append(("login_hint", login_hint))
    if hd:
        params.append(("hd", hd))
    return provider.auth_url + "?" + urlencode(params)
