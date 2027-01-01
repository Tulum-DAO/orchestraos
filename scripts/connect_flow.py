#!/usr/bin/env python3
"""One-button Connect: the gateway pair's logic (contract/notes/connect.md). watch_gateway's /connect/* handlers are
thin: they check the transport (no Funnel; the owner on the tailnet-identity path), run one of these in an executor,
and turn the Outcome into a response. Nothing here imports aiohttp.

  start(card, provider, device)        POST /connect/<provider>/start {card}      -> {launch_url, episode, expires_at}
  launch(t, provider)                  GET  /connect/<provider>/start?t=<launch>  -> 302 to the provider + cookie
  start_by_card(card, provider, who)   GET  /connect/<provider>/start?card=<id>   -> the same, for a plain link
  callback(provider, query, cookie)    GET  /connect/<provider>/callback          -> the done hop or a page
  status(episode)                      GET  /connect/episodes/<id>                -> {state, reason?, account_masked?}

Network calls go through HTTP_POST and JWKS_FETCH (module attributes), so a test injects both and never touches the
network. No code, state, token, verifier or nonce ever reaches an audit line, a log line, a response body or an
error: the outcome carries fixed reason codes.
"""
from __future__ import annotations

import html
import json
import os
import re
import secrets as _secrets
import sys
from dataclasses import dataclass, field
from urllib.parse import urlencode

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import connect_card as cc  # noqa: E402
import connect_providers as cp  # noqa: E402
import connect_store as cs  # noqa: E402
import secret_store as ss  # noqa: E402
from connect_store import ConnectError  # noqa: E402

CARD_RE = re.compile(r"^apr_[A-Za-z0-9_]{1,64}$")
DONE_URL = "orchestraos://connect/done"
HTTP_TIMEOUT_S = 15.0
MAX_RESPONSE_BYTES = 256 * 1024
#: connect_callback results (the audit's vocabulary, contract/notes/connect.md)
RESULTS = ("ok", "launch_unknown", "state_unknown", "state_used", "expired", "cookie_mismatch", "identity_mismatch",
           "account_mismatch", "hd_mismatch", "scope_narrowed", "provider_error", "exchange_failed",
           # not in the design's list: a second episode for a card another episode already connected, a card
           # withdrawn or expired while the operator was signing in, and a store that failed after every check
           # passed (nothing stored: the card stays open)
           "already_connected", "card_closed", "store_failed")
REASON_WORDS = {
    "launch_unknown": "this sign-in link is not valid any more",
    "launch_used": "this sign-in link was already used",
    "state_unknown": "this sign-in is not one the server started",
    "state_used": "this sign-in was already finished",
    "expired": "the sign-in took longer than 10 minutes",
    "cookie_mismatch": "the sign-in finished in a different browser from the one it started in",
    "identity_mismatch": "the provider's answer could not be verified",
    "account_mismatch": "you signed in with a different account from the one this card asks for",
    "hd_mismatch": "you signed in with an account outside the card's domain",
    "scope_narrowed": "a permission the card needs was not granted",
    "provider_error": "the provider refused the sign-in",
    "exchange_failed": "the server could not complete the sign-in with the provider",
    "store_failed": "the token could not be stored",
    "already_connected": "this card is already connected",
    "card_closed": "the card was withdrawn or expired while you were signing in",
}


@dataclass
class Outcome:
    """What a route answers. kind: json | redirect | page. cookie: set the binding cookie to this value;
    clear_cookie: expire it. Never holds a secret except `location` on the redirect to the provider (which must
    carry the state) and `cookie` (an HMAC of the state)."""
    kind: str
    status: int = 200
    body: dict = field(default_factory=dict)
    location: str | None = None
    cookie: str | None = None
    clear_cookie: bool = False
    html: str | None = None
    csp_nonce: str | None = None


# ----------------------------------------------------------------------------------------------- network seams

def _json_or_none(raw: bytes):
    try:
        v = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return v if isinstance(v, dict) else None


def _urllib_post(url: str, form: dict, timeout: float = HTTP_TIMEOUT_S):
    """(status, JSON object or None). 0 for a transport failure. Never raises, never returns a body as text."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=urlencode(form).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - registry https URLs only
            return r.status, _json_or_none(r.read(MAX_RESPONSE_BYTES))
    except urllib.error.HTTPError as e:
        try:
            return e.code, _json_or_none(e.read(MAX_RESPONSE_BYTES))
        except Exception:  # noqa: BLE001
            return e.code, None
    except Exception:  # noqa: BLE001 - a transport failure is a fixed code
        return 0, None


def _urllib_get_json(url: str, timeout: float = HTTP_TIMEOUT_S):
    import urllib.request
    with urllib.request.urlopen(url, timeout=timeout) as r:  # noqa: S310 - registry https URLs only
        v = _json_or_none(r.read(MAX_RESPONSE_BYTES))
    if v is None:
        raise ValueError("not a JSON object")
    return v


HTTP_POST = _urllib_post
JWKS_FETCH = _urllib_get_json


# ----------------------------------------------------------------------------------------------- helpers

def _approvals():
    from approval_schema import ApprovalStore
    return ApprovalStore(db_path=os.environ.get("APPROVAL_DB_PATH") or None)


def _audit(event: str, **kw) -> None:
    try:
        ss.audit({"event": event, **{k: v for k, v in kw.items() if v is not None}})
    except Exception as e:  # noqa: BLE001 - the audit never decides an outcome; the type only
        print(f"[connect] audit failed: {type(e).__name__}", file=sys.stderr)


def _load_card(card_id, provider_id: str, store) -> tuple[dict, dict]:
    if not isinstance(card_id, str) or not CARD_RE.match(card_id):
        raise ConnectError(404, "not_found")
    row = store.get(card_id)
    spec = cc.spec_of(row)
    if spec is None or spec["provider"] != provider_id:
        raise ConnectError(404, "not_found")
    if row.get("status") != "pending":
        raise ConnectError(409, "already_connected" if row.get("answer") == "connected" else "not_pending")
    if cc.expired(spec):
        raise ConnectError(410, "expired")
    return row, spec


def _new_episode(card_id, provider_id, device, client, store, with_launch):
    provider = cp.get(provider_id)
    _row, spec = _load_card(card_id, provider_id, store)
    cp.base_url()                                           # 503 not_configured before anything is minted
    cp.client_credentials(provider, spec["client"])         # 503 client_missing: the install has not added its own
    ep, launch = cs.create(card_id=card_id, seat=spec["seat"], provider=provider_id, name=spec["name"],
                           scopes=spec["scopes"], expected_account=spec["account"], expected_hd=spec["hd"],
                           device=device, client=client, with_launch=with_launch)
    _audit("connect_started", episode=ep["id"], seat=spec["seat"], provider=provider_id, scopes=spec["scopes"],
           device=device, card_id=card_id)
    return provider, ep, launch


def _redirect_to_provider(provider, ep: dict, opened: dict, via: str) -> Outcome:
    client_id, _secret = cp.client_credentials(provider, _card_client(ep))
    url = cp.authorize_url(provider, client_id=client_id, state=opened["state"], challenge=opened["challenge"],
                           nonce=opened["nonce"], scopes=ep["scopes"], login_hint=ep.get("expected_account"),
                           hd=ep.get("expected_hd"))
    _audit("connect_launched", episode=ep["id"], provider=provider.id, via=via)
    return Outcome("redirect", 302, location=url, cookie=cs.cookie_value(opened["state"]))


def _card_client(ep: dict) -> str:
    """The client NAME, read back from the card (never stored in the episode: one source)."""
    spec = cc.spec_of(_approvals().get(ep["card_id"]))
    if spec is None:
        raise ConnectError(404, "not_found")
    return spec["client"]


def page(status: int, title: str, words: str, post: dict | None = None, origin: str | None = None) -> Outcome:
    """A plain page for a browser: no external resource, no script unless it posts the result to the configured
    dashboard origin (never '*')."""
    nonce = None
    script = ""
    if post is not None and origin:
        nonce = _secrets.token_urlsafe(16)
        script = (f'<script nonce="{nonce}">try{{window.opener&&window.opener.postMessage('
                  f'{json.dumps(post)},{json.dumps(origin)});}}catch(e){{}}</script>')
    doc = ("<!doctype html><html><head><meta charset=\"utf-8\"><meta name=\"viewport\" "
           "content=\"width=device-width,initial-scale=1\"><title>" + html.escape(title) + "</title></head>"
           "<body style=\"font-family:system-ui,sans-serif;margin:2rem;max-width:34rem\"><h1 style=\"font-size:1.3rem\">"
           + html.escape(title) + "</h1><p>" + html.escape(words) + "</p>" + script + "</body></html>")
    return Outcome("page", status, html=doc, csp_nonce=nonce)


def _refusal_page(e: ConnectError) -> Outcome:
    words = REASON_WORDS.get(e.code, e.detail or e.code)
    return page(e.status, "Connect did not start", words[:1].upper() + words[1:] + ".")


def owner_logins() -> set:
    """The install's owner logins for the ?card= start: the admin logins of ORCHESTRA_TAILSCALE_USERS, else
    <data_dir>/state/tailscale-users. The same reading as api/src/lib/tailscale-identity.ts parseTailscaleUsers:
    `login [role]` per line, # starts a comment, a login has an @, no role = admin, any other word after a login
    makes it a member, and a login listed twice takes the least privilege. No file = nobody."""
    raw = os.environ.get("ORCHESTRA_TAILSCALE_USERS") or ""
    if not raw:
        try:
            from orchestra_cli.settings import data_dir
            with open(os.path.join(str(data_dir()), "state", "tailscale-users"), encoding="utf-8") as f:
                raw = f.read(65536)
        except OSError:
            return set()
    roles: dict = {}

    def least(a, b):
        return "member" if "member" in (a, b) else ("admin" if "admin" in (a, b) else None)
    for line in raw.splitlines():
        last, pending = None, None
        for tok in [t.strip().lower() for t in re.split(r"[\s,]+", re.sub(r"#.*$", "", line)) if t.strip()]:
            if tok in ("admin", "member") or "@" not in tok:
                role = tok if tok in ("admin", "member") else "member"
                if last is not None:
                    roles[last] = least(roles.get(last), role)
                else:
                    pending = least(pending, role)
                continue
            roles.setdefault(tok, None)
            if pending:
                roles[tok] = least(roles[tok], pending)
                pending = None
            last = tok
    return {login for login, role in roles.items() if role in (None, "admin")}


# ----------------------------------------------------------------------------------------------- routes

def start(card_id, provider_id: str, device: str, client: str = "app", store=None) -> Outcome:
    """POST /connect/<provider>/start {card}: mint the launch for one device."""
    store = store or _approvals()
    try:
        provider, ep, launch = _new_episode(card_id, provider_id, device, client, store, True)
    except ConnectError as e:
        return Outcome("json", e.status, {"ok": False, "error": e.code, **({"detail": e.detail} if e.detail else {})})
    return Outcome("json", 200, {"ok": True, "launch_url": cp.launch_url(provider, launch), "episode": ep["id"],
                                 "expires_at": cs._iso(ep["expires"])})


def launch(token, provider_id: str) -> Outcome:
    """GET /connect/<provider>/start?t=: burn the launch token, draw state/PKCE/nonce, set the cookie, 302."""
    try:
        provider = cp.get(provider_id)
        ep, opened, reason = cs.launch(token, provider_id)
        if reason:
            _audit("connect_callback", stage="launch", episode=(ep or {}).get("id"), provider=provider_id,
                   result="expired" if reason == "expired" else "launch_unknown")
            raise ConnectError(410 if reason == "expired" else 400, reason)
        return _redirect_to_provider(provider, ep, opened, "launch")
    except ConnectError as e:
        return _refusal_page(e)


def start_by_card(card_id, provider_id: str, who: str, store=None) -> Outcome:
    """GET /connect/<provider>/start?card=: the tailnet-identity start. The handler has already checked that the
    request came through Tailscale Serve from the owner, and not through Funnel."""
    store = store or _approvals()
    try:
        provider, ep, _ = _new_episode(card_id, provider_id, who, "browser", store, False)
        ep, opened = cs.open_now(ep["id"])
        return _redirect_to_provider(provider, ep, opened, "card")
    except ConnectError as e:
        return _refusal_page(e)


def status(ep_id) -> Outcome:
    ep = cs.get(ep_id)
    if ep is None:
        return Outcome("json", 404, {"ok": False, "error": "not_found"})
    return Outcome("json", 200, {"ok": True, **cs.public_view(ep)})


def _finish_page(ep: dict | None, result: str, provider, account_masked: str | None = None) -> Outcome:
    """The callback's answer: the app gets the done hop (no secret in it); a browser a page (and, from the web
    dashboard, a postMessage to its configured origin only)."""
    ok = result == "ok"
    if ep is not None and ep.get("client") == "app":
        q = urlencode({"episode": ep["id"], "result": "ok" if ok else "failed"})
        return Outcome("redirect", 302, location=f"{DONE_URL}?{q}", clear_cookie=True)
    label = provider.label if provider is not None else "the provider"
    if ok:
        out = page(200, f"{label} connected", f"Connected {label}" + (f" as {account_masked}" if account_masked
                                                                      else "") + ". You can close this tab.",
                   post={"type": "orchestra-connect", "episode": ep["id"], "result": "ok"} if ep else None,
                   origin=cp.config()["dashboard_origin"] if ep and ep.get("client") == "web" else None)
    else:
        words = REASON_WORDS.get(result, result)
        out = page(400 if result != "expired" else 410, "Connect did not finish",
                   words[:1].upper() + words[1:] + ". Ask again from the card.",
                   post={"type": "orchestra-connect", "episode": ep["id"], "result": "failed"} if ep else None,
                   origin=cp.config()["dashboard_origin"] if ep and ep.get("client") == "web" else None)
    out.clear_cookie = True
    return out


def _fail(ep: dict | None, result: str, provider, finish: bool = True) -> Outcome:
    _audit("connect_callback", episode=(ep or {}).get("id"), provider=getattr(provider, "id", None), result=result)
    if ep is not None and finish:
        try:
            cs.finish(ep["id"], "expired" if result == "expired" else "failed", reason=result)
        except ConnectError:
            pass
    return _finish_page(ep, result, provider)


def _exchange(provider, ep: dict, code: str):
    """The token request, server to server: the code, our client, the exact redirect and the PKCE verifier.
    (status, body) from HTTP_POST; body is a JSON object or None."""
    client_id, client_secret = cp.client_credentials(provider, _card_client(ep))
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": cp.redirect_uri(provider),
            "client_id": client_id, "client_secret": client_secret, "code_verifier": ep["verifier"]}
    return client_id, HTTP_POST(provider.token_url, form)


def _verify_identity(provider, ep: dict, client_id: str, body: dict):
    """(claims, None) or (None, identity_mismatch | account_mismatch | hd_mismatch): connect_idtoken.verify against
    the provider's JWKS (fetched through JWKS_FETCH, looked up at call time so a test's stand-in is used)."""
    import connect_idtoken as IT
    return IT.verify(body.get("id_token"), provider=provider, client_id=client_id, nonce=ep.get("nonce"),
                     account=ep.get("expected_account"), hd=ep.get("expected_hd"),
                     fetch=lambda url: JWKS_FETCH(url))


def _resume(card_id: str, store=None) -> None:
    """Resume the asking seat, as a secure form's submit does (approval_resume.fire_resume)."""
    ss._resume(card_id, store or _approvals())


def _deliver(provider, ep: dict, body: dict, claims: dict) -> str:
    """Store the refresh token by reference (secret_store.store_connected: kind oauth_refresh under the card's seat
    and NAME, the card answered in the same locked step) and resume the seat. Returns the masked account."""
    from datetime import datetime, timezone
    account = str(claims.get("email") or "").lower()
    value = {"refresh_token": body["refresh_token"], "provider": provider.id,
             "client_ref": {"seat": cp.config()["client_seat"], "name": _card_client(ep)},
             "scopes": list(ep["scopes"]), "account": account, "hd": claims.get("hd"),
             "obtained_at": datetime.now(timezone.utc).isoformat()}
    store = _approvals()
    try:
        ss.store_connected(ep["card_id"], json.dumps(value), surface="connect", store=store, resume=False)
    except ss.SecretError as e:
        raise ConnectError(e.status, e.code) from None
    _resume(ep["card_id"], store)
    return cc.mask_account(account)


def _card_closed(ep: dict, provider) -> str | None:
    """None while the episode's card is still pending and unexpired; else already_connected (another episode
    connected it) or card_closed (withdrawn, answered otherwise, expired, gone)."""
    try:
        _load_card(ep["card_id"], provider.id, _approvals())
        return None
    except ConnectError as e:
        return "already_connected" if e.code == "already_connected" else "card_closed"


def callback(provider_id: str, query: dict, cookie) -> Outcome:
    """GET /connect/<provider>/callback?code&state (or ?error&state). Order: the state (burned here, pass or fail),
    the expiry, the cookie, the provider's error, the exchange, the id_token, the scopes, the store."""
    try:
        provider = cp.get(provider_id)
    except ConnectError:
        return page(404, "Connect did not finish", "Unknown provider.")
    state = query.get("state")
    ep, reason = cs.take_state(state, provider_id)
    if reason:
        # state_used: the episode already has its outcome (maybe ok); it is never overwritten.
        return _fail(ep, reason, provider, finish=reason not in ("state_used", "expired"))
    if not cs.cookie_matches(state, cookie):
        return _fail(ep, "cookie_mismatch", provider)
    if query.get("error") or not isinstance(query.get("code"), str) or not query.get("code"):
        return _fail(ep, "provider_error", provider)
    try:
        client_id, (st, body) = _exchange(provider, ep, query["code"])
    except ConnectError:
        return _fail(ep, "exchange_failed", provider)
    if st != 200 or not isinstance(body, dict) or not isinstance(body.get("id_token"), str):
        return _fail(ep, "exchange_failed", provider)
    claims, bad = _verify_identity(provider, ep, client_id, body)
    if bad:
        return _fail(ep, bad, provider)
    missing = cp.missing_scopes(provider, ep["scopes"], body.get("scope"))
    if missing:
        return _fail(ep, "scope_narrowed", provider)
    if not isinstance(body.get("refresh_token"), str) or not body["refresh_token"]:
        return _fail(ep, "exchange_failed", provider)
    # The card may have been answered, withdrawn or expired while the operator was on the provider's pages: look
    # again right before storing. A token that is not stored is dropped, NOT revoked: Google's revoke ends the whole
    # grant for this client and account, which would also kill a token stored for the same account (the winning
    # episode's, or an earlier Connect's). contract/notes/connect.md lists it as a known limit.
    closed = _card_closed(ep, provider)
    if closed:
        return _fail(ep, closed, provider)
    try:
        masked = _deliver(provider, ep, body, claims)
    except ConnectError as e:
        if e.code == "not_pending":
            return _fail(ep, _card_closed(ep, provider) or "card_closed", provider)
        return _fail(ep, "store_failed", provider)
    cs.finish(ep["id"], "ok", account_masked=masked)
    _audit("connect_callback", episode=ep["id"], provider=provider.id, result="ok")
    return _finish_page(ep, "ok", provider, masked)
