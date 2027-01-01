#!/usr/bin/env python3
"""One-button Connect: the episode store (contract/notes/connect.md).

An episode is one attempt to connect one card: the launch token a device was handed, then the OAuth state, the PKCE
verifier and the OIDC nonce the gateway drew when the browser arrived. It lives server-side only, under the secret
store's rules:

  <data_dir>/state/secrets/.connect/            0700, a real directory of this user (a symlink is never followed)
  <data_dir>/state/secrets/.connect/<id>.json   0600, written temp + fsync + rename, O_NOFOLLOW
  <data_dir>/state/secrets/.connect/.cookie_key 0600, per-install key for the browser-binding cookie

Every change runs under the secret store's lock (secret_store._lock). What is kept:

  launch token   256 bits, handed to ONE device, valid LAUNCH_TTL_S (120 s), single use. Only its SHA-256 is stored.
  state          256 bits, drawn at launch, single use: burned on the first callback that names it, pass or fail.
                 Only its SHA-256 is stored; the lookup compares in constant time.
  PKCE verifier  S256. It never leaves the server: the provider sees only the challenge, the token endpoint the
                 verifier (server to server).
  nonce          the OIDC nonce the id_token must carry back.
  expiry         EPISODE_TTL_S (10 minutes) from the start, whatever happens.

Nothing here ever goes into a log, an audit line, a response or an error: the callers get fixed reason codes.
"""
from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import re
import secrets as _secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import secret_store as ss  # noqa: E402

DIR_NAME = ".connect"
EPISODE_TTL_S = 600
LAUNCH_TTL_S = 120
KEEP_S = 24 * 3600                 # a finished episode is kept this long for the status route, then swept
LOCK_WAIT_S = 10
EPISODE_ID_RE = re.compile(r"^cep_[a-z0-9]{24}$")
STATUSES = ("pending", "opened", "ok", "failed", "expired")
CLIENTS = ("app", "web", "browser")
COOKIE_NAME = "__Host-connect"


class ConnectError(Exception):
    """A refusal with an HTTP-shaped status and a fixed reason code. Never carries a token."""

    def __init__(self, status: int, code: str, detail: str = ""):
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail


def _now() -> float:
    return time.time()


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def connect_dir() -> Path:
    """The episode dir, made 0700 (and the secrets root above it) or refused when either is not a real directory."""
    root = ss.secrets_root()
    ss._mkdir_private(root)
    d = root / DIR_NAME
    ss._mkdir_private(d)
    return d


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _path(ep_id: str) -> Path:
    if not isinstance(ep_id, str) or not EPISODE_ID_RE.match(ep_id):
        raise ConnectError(404, "not_found")
    return connect_dir() / f"{ep_id}.json"


def _load(p: Path) -> dict | None:
    """One episode file, or None (missing, a symlink, unreadable, not an object). O_NOFOLLOW: never a link."""
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as f:
            ep = json.loads(f.read().decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return ep if isinstance(ep, dict) and EPISODE_ID_RE.match(str(ep.get("id") or "")) else None


def _save(ep: dict) -> None:
    ss._write_private(_path(ep["id"]), json.dumps(ep, sort_keys=True).encode("utf-8"))


def _episodes():
    d = connect_dir()
    for p in sorted(d.glob("cep_*.json")):
        if p.is_symlink():
            continue
        ep = _load(p)
        if ep is not None and p.name == f"{ep['id']}.json":
            yield ep


_INDEX = {"launch_hash": "L-", "state_hash": "S-"}
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
SWEEP_EVERY_S = 60


def _index_path(field: str, digest: str) -> Path:
    return connect_dir() / f"{_INDEX[field]}{digest}"


def _write_index(field: str, digest: str, ep_id: str) -> None:
    ss._write_private(_index_path(field, digest), ep_id.encode("ascii"))


def _find(field: str, token: str) -> dict | None:
    """The episode whose `field` (a SHA-256 hex) matches token's hash, found through its index file (named by the
    hash: one lookup, never a scan of the episodes, so an unauthenticated request does bounded work). The episode's
    own hash is then compared in constant time, so a stale or forged index file finds nothing."""
    want = _hash(token)
    try:
        fd = os.open(_index_path(field, want), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            ep_id = f.read(64).decode("ascii", "replace")
    except OSError:
        return None
    ep = get(ep_id)
    have = (ep or {}).get(field)
    if isinstance(have, str) and len(have) == len(want) and hmac.compare_digest(have, want):
        return ep
    return None


def _sweep_locked(now: float) -> None:
    """Episodes older than KEEP_S and their index files go; at most once per SWEEP_EVERY_S."""
    d = connect_dir()
    mark = d / ".swept"
    try:
        if now - os.lstat(mark).st_mtime < SWEEP_EVERY_S:
            return
    except FileNotFoundError:
        pass
    live = set()
    for ep in list(_episodes()):
        if now - float(ep.get("created") or 0) > KEEP_S:
            try:
                _path(ep["id"]).unlink()
            except OSError:
                pass
        else:
            live.add(ep["id"])
    for p in d.iterdir():
        if p.name[:2] in ("L-", "S-") and _HEX64.match(p.name[2:]) and not p.is_symlink():
            try:
                if p.read_text(encoding="ascii", errors="replace")[:64] not in live:
                    p.unlink()
            except OSError:
                pass
    ss._write_private(mark, b"")
    os.utime(mark, (now, now))


def _read_key(p: Path) -> bytes | None:
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise ConnectError(500, "store_failed", "cookie key is a symlink")
        raise
    with os.fdopen(fd, "rb") as f:
        return f.read() or None


def _cookie_key() -> bytes:
    """The install's cookie key, made once: created under the store lock after a second look, so two first-ever
    launches at once cannot each write their own key (one would then fail cookie_mismatch)."""
    p = connect_dir() / ".cookie_key"
    key = _read_key(p)
    if key is None:
        with ss._lock(LOCK_WAIT_S):
            key = _read_key(p)
            if key is None:
                ss._write_private(p, _secrets.token_bytes(32))
                key = _read_key(p)
    return key


def cookie_value(state: str) -> str:
    """The browser-binding cookie for a state: an HMAC under the install's key, so the cookie reveals nothing."""
    return hmac.new(_cookie_key(), b"connect-cookie\0" + state.encode("utf-8"), hashlib.sha256).hexdigest()


def cookie_matches(state: str, cookie) -> bool:
    if not isinstance(cookie, str) or not cookie:
        return False
    want = cookie_value(state)
    return len(cookie) == len(want) and hmac.compare_digest(cookie, want)


def pkce_challenge(verifier: str) -> str:
    import base64
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


# ----------------------------------------------------------------------------------------------- the episode

def create(*, card_id: str, seat: str, provider: str, name: str, scopes: list, expected_account: str | None,
           expected_hd: str | None, device: str, client: str = "app", now: float | None = None,
           with_launch: bool = True) -> tuple[dict, str | None]:
    """A new episode for one card. Returns (episode, launch token). The launch token is handed out once and kept
    only as its hash. with_launch False (the tailnet-identity start): no launch token, the caller opens it at once."""
    if client not in CLIENTS:
        client = "app"
    now = _now() if now is None else now
    launch = _secrets.token_urlsafe(32) if with_launch else None
    ep = {
        "id": "cep_" + "".join(_secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(24)),
        "card_id": card_id, "seat": seat, "provider": provider, "name": name, "scopes": list(scopes),
        "expected_account": expected_account, "expected_hd": expected_hd, "device": device, "client": client,
        "launch_hash": _hash(launch) if launch else None, "launch_expires": now + LAUNCH_TTL_S,
        "launch_used": not with_launch,
        "state_hash": None, "verifier": None, "nonce": None, "state_used": False,
        "created": now, "expires": now + EPISODE_TTL_S, "status": "pending", "reason": None,
        "account_masked": None,
    }
    with ss._lock(LOCK_WAIT_S):
        _sweep_locked(now)
        _save(ep)
        if launch:
            _write_index("launch_hash", ep["launch_hash"], ep["id"])
    return ep, launch


def _open_locked(ep: dict, now: float) -> dict:
    """Draw the state, the PKCE verifier and the nonce; the episode becomes `opened`. Returns the secrets the
    caller needs for the redirect ONCE: {state, challenge, nonce}. Only the state's hash is kept."""
    state = _secrets.token_urlsafe(32)                 # 256 bits
    verifier = _secrets.token_urlsafe(64)              # 86 characters of the RFC 7636 alphabet
    nonce = _secrets.token_urlsafe(32)
    ep.update(state_hash=_hash(state), verifier=verifier, nonce=nonce, status="opened", opened=now)
    _save(ep)
    _write_index("state_hash", ep["state_hash"], ep["id"])
    return {"state": state, "challenge": pkce_challenge(verifier), "nonce": nonce}


def launch(token, provider: str, now: float | None = None) -> tuple[dict | None, dict | None, str | None]:
    """Redeem a launch token: (episode, {state, challenge, nonce}, None) or (episode or None, None, reason).
    reason: launch_unknown | launch_used | expired. A token is burned by its first use, pass or fail."""
    now = _now() if now is None else now
    if not isinstance(token, str) or not (16 <= len(token) <= 128):
        return None, None, "launch_unknown"
    with ss._lock(LOCK_WAIT_S):
        ep = _find("launch_hash", token)
        if ep is None or ep.get("provider") != provider:
            return None, None, "launch_unknown"
        if ep.get("launch_used"):
            return ep, None, "launch_used"
        ep["launch_used"] = True
        if now > float(ep["launch_expires"]) or now > float(ep["expires"]) or ep.get("status") != "pending":
            if ep.get("status") in ("pending", "opened"):
                ep.update(status="expired", reason="expired")
            _save(ep)
            return ep, None, "expired"
        return ep, _open_locked(ep, now), None


def open_now(ep_id: str, now: float | None = None) -> tuple[dict, dict]:
    """Open an episode made without a launch token (the tailnet-identity start)."""
    now = _now() if now is None else now
    with ss._lock(LOCK_WAIT_S):
        ep = _load(_path(ep_id))
        if ep is None or ep.get("status") != "pending" or ep.get("launch_hash") is not None:
            raise ConnectError(409, "not_pending")
        return ep, _open_locked(ep, now)


def take_state(state, provider: str, now: float | None = None) -> tuple[dict | None, str | None]:
    """The callback's first step: find the episode by its state and BURN the state, pass or fail.
    (episode, None) to go on, or (episode or None, reason): state_unknown | state_used | expired."""
    now = _now() if now is None else now
    if not isinstance(state, str) or not (16 <= len(state) <= 128):
        return None, "state_unknown"
    with ss._lock(LOCK_WAIT_S):
        ep = _find("state_hash", state)
        if ep is None:
            return None, "state_unknown"
        if ep.get("state_used"):
            return ep, "state_used"
        ep["state_used"] = True
        if ep.get("provider") != provider:
            ep.update(status="failed", reason="state_unknown")
            _save(ep)
            return None, "state_unknown"
        if now > float(ep["expires"]) or ep.get("status") != "opened":
            ep.update(status="expired", reason="expired")
            _save(ep)
            return ep, "expired"
        _save(ep)
        return ep, None


def finish(ep_id: str, status: str, reason: str | None = None, account_masked: str | None = None) -> dict:
    """Record the outcome. The verifier and nonce are dropped: a finished episode keeps no secret."""
    if status not in ("ok", "failed", "expired"):
        raise ValueError(status)
    with ss._lock(LOCK_WAIT_S):
        ep = _load(_path(ep_id))
        if ep is None:
            raise ConnectError(404, "not_found")
        ep.update(status=status, reason=reason, account_masked=account_masked, verifier=None, nonce=None,
                  finished=_now())
        _save(ep)
        return ep


def get(ep_id: str) -> dict | None:
    try:
        p = _path(ep_id)
    except ConnectError:
        return None
    return _load(p)


def public_view(ep: dict, now: float | None = None) -> dict:
    """What GET /connect/episodes/<id> serves: {state, reason?, account_masked?, expires_at}. No secret, no hash."""
    now = _now() if now is None else now
    status = ep.get("status") if ep.get("status") in STATUSES else "failed"
    reason = ep.get("reason")
    if status in ("pending", "opened") and now > float(ep.get("expires") or 0):
        status, reason = "expired", "expired"
    out = {"episode": ep.get("id"), "state": status, "expires_at": _iso(float(ep.get("expires") or 0)),
           "provider": ep.get("provider"), "card_id": ep.get("card_id")}
    if reason and status in ("failed", "expired"):
        out["reason"] = reason
    if ep.get("account_masked") and status == "ok":
        out["account_masked"] = ep["account_masked"]
    return out
