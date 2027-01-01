#!/usr/bin/env python3
"""One-button Connect: the ONE owner of refresh (contract/notes/connect.md). connect_token.py and any in-process
caller get an access token here; nobody reads the refresh token itself (secret_store.read refuses kind oauth_refresh).

  access_token(seat, NAME)   an access token for the seat's connected account. Cached in this process's memory only
                             (never a file), refreshed when it has under 60 s left. The store lock is held only to
                             read and to record, never across the provider call.
  revoke(seat, NAME)         POST the provider's revoke endpoint first (NAME and its .prev), then delete both and
                             audit `revoked` (a 400 invalid_token = already dead = confirmed); when the provider
                             does not confirm one, keep it aside (0600), audit
                             `revoke_failed`, exit non-zero, and let the sweep retry (retry_pending_revokes).
                             Any open Connect card for NAME is withdrawn either way.

Rules:
  - a new refresh token in a refresh answer rotates the file (the old one moves to .prev), audited `stored`
    (surface refresh) with its fingerprint
  - every refresh is audited `token_refreshed {fp}` (the refresh token's fingerprint, never an access token)
  - invalid_grant marks the token dead (audit `token_dead {reason}`); a dead token is refused without another call,
    and at most ONE re-Connect card per seat and NAME is filed per 24 h (audit `reconnect_carded`). A new Connect
    (a later `stored` line) brings it back.
No token, code or secret ever reaches an audit line, a log line, an error or stdout (connect_token.py writes the
access token to a pipe, nothing else).
"""
from __future__ import annotations

import json
import os
import re
import secrets as _secrets
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import secret_store as ss  # noqa: E402

LEEWAY_S = 60
RECARD_S = 24 * 3600
LOCK_WAIT_S = 30
_CACHE: dict = {}                  # (seat, NAME) -> (access token, expires at epoch): memory only


class TokenError(Exception):
    """A refusal with a fixed code. Never carries a token."""

    def __init__(self, status: int, code: str, detail: str = ""):
        super().__init__(code)
        self.status, self.code, self.detail = status, code, detail


def _http_post():
    import connect_flow
    return connect_flow.HTTP_POST


def _index(seat: str, name: str) -> tuple[dict, dict]:
    """ONE read of the audit: (the file-kinds map for the store's reads, {stored, dead, carded}: the epoch of the
    latest `stored` (not rolled back), `token_dead` and `reconnect_carded` line for this seat and NAME, 0 when none)."""
    lines = ss._audit_lines()
    stored = ss._stored_events(lines)
    out = {"stored": 0.0, "dead": 0.0, "carded": 0.0}
    for e in stored:
        if e.get("seat") == seat and e.get("name") == name and e.get("kind") == ss.OAUTH_KIND:
            out["stored"] = max(out["stored"], _ts(e))
    for e in lines:
        if e.get("seat") != seat or e.get("name") != name:
            continue
        if e.get("event") == "token_dead":
            out["dead"] = max(out["dead"], _ts(e))
        elif e.get("event") == "reconnect_carded":
            out["carded"] = max(out["carded"], _ts(e))
    return ss._file_kinds(stored), out


def _events(seat: str, name: str) -> dict:
    return _index(seat, name)[1]


def _ts(e: dict) -> float:
    try:
        return datetime.fromisoformat(e.get("ts")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _is_dead(ev: dict) -> bool:
    return ev["dead"] > 0 and ev["dead"] >= ev["stored"]


def _load_locked(seat: str, name: str, kinds: dict | None = None) -> dict:
    kinds = ss._file_kinds() if kinds is None else kinds
    if kinds.get((seat, name)) != ss.OAUTH_KIND:
        raise TokenError(404, "not_connected", f"no Connect token named {name}: ask with connect_request.py")
    try:
        raw = ss._read_nolock(seat, name, allow_oauth=True, kinds=kinds)
    except ss.SecretError as e:
        raise TokenError(e.status, "not_connected" if e.code == "not_found" else e.code) from None
    try:
        value = json.loads(raw)
    except ValueError:
        value = None
    if not (isinstance(value, dict) and isinstance(value.get("refresh_token"), str)
            and isinstance(value.get("client_ref"), dict)):
        raise TokenError(500, "bad_token_file")
    return value


def _client(value: dict, kinds: dict | None = None):
    import connect_providers as cp
    from connect_store import ConnectError
    try:
        provider = cp.get(value.get("provider"))
        cid, secret = cp.client_credentials(
            provider, value["client_ref"].get("name"),
            reader=lambda seat, name, field=None: ss._read_nolock(seat, name, field=field, kinds=kinds))
    except ConnectError as e:
        raise TokenError(e.status, e.code, e.detail) from None
    return provider, cid, secret


def _rotate_locked(seat: str, name: str, value: dict) -> str:
    """Write the new value (a rotated refresh token); the old file moves to .prev. Audited `stored` with the
    rotated token's fingerprint. Rolled back whole on any failure."""
    d = ss.seat_dir(seat)
    target = d / name
    prev = target.with_name(name + ".prev")
    if target.is_symlink() or prev.is_symlink():
        raise TokenError(500, "store_failed")
    data = json.dumps(value).encode("utf-8")
    aside = None
    if prev.exists():
        aside = prev.with_name(f".{prev.name}.aside-{_secrets.token_hex(4)}")
        os.replace(prev, aside)
    os.replace(target, prev)
    try:
        ss._write_private(target, data)
        fp = ss.fingerprint(value["refresh_token"].encode("utf-8"))
        ss.audit({"event": "stored", "seat": seat, "name": name, "kind": ss.OAUTH_KIND, "fields": ["value"],
                  "attempt": _secrets.token_hex(8), "bytes": [len(data)], "fp": fp, "submitted_by": "connect",
                  "surface": "refresh"})
    except BaseException:
        target.unlink(missing_ok=True)
        os.replace(prev, target)
        if aside is not None:
            os.replace(aside, prev)
        raise
    if aside is not None:
        aside.unlink(missing_ok=True)
    return fp


def _fp(value: dict) -> str:
    return ss.fingerprint(value["refresh_token"].encode("utf-8"))


def access_token(seat: str, name: str, now: float | None = None) -> str:
    """An access token for seat's connected NAME. TokenError: not_connected | dead | refresh_failed | client_missing.

    The store lock is never held across the provider call (fleet lead ruling B): the stored token and the client are
    read under the lock, the lock is released, the refresh is POSTed, then a short locked compare-and-set records the
    outcome against the token's fingerprint. If someone else changed the token meanwhile (a rotation, a new
    Connect), theirs is kept: a rotation of ours is dropped, and an invalid_grant for the old token is retried once
    with the new one instead of marking it dead."""
    if not (ss.SEAT_RE.match(seat or "") and ss.NAME_RE.match(name or "")):
        raise TokenError(400, "bad_name")
    now = time.time() if now is None else now
    hit = _CACHE.get((seat, name))
    if hit and hit[1] - LEEWAY_S > now:
        return hit[0]
    dead_value = None
    for _attempt in range(2):
        with ss._lock(LOCK_WAIT_S):                       # 1. snapshot (short)
            kinds, ev = _index(seat, name)
            value = _load_locked(seat, name, kinds)
            if _is_dead(ev):
                dead_value = value
                break
            provider, cid, secret = _client(value, kinds)
        fp0 = _fp(value)
        status, body = _http_post()(provider.token_url, {      # 2. the network, with no lock held
            "grant_type": "refresh_token", "refresh_token": value["refresh_token"],
            "client_id": cid, "client_secret": secret})
        body = body if isinstance(body, dict) else {}
        ok = status == 200 and isinstance(body.get("access_token"), str) and body["access_token"]
        if not ok and body.get("error") != "invalid_grant":
            raise TokenError(502, "refresh_failed", f"the provider answered {status or 'nothing'}: try again")
        with ss._lock(LOCK_WAIT_S):                       # 3. compare-and-set (short)
            kinds, _ev = _index(seat, name)
            try:
                current = _load_locked(seat, name, kinds)
            except TokenError:
                current = None                             # revoked meanwhile
            same = current is not None and _fp(current) == fp0
            if ok and current is None:                     # revoked meanwhile: the seat was told it cannot use it
                _CACHE.pop((seat, name), None)
                raise TokenError(404, "not_connected", f"{name} was revoked")
            if ok:
                fp = fp0
                new_rt = body.get("refresh_token")
                if same and isinstance(new_rt, str) and new_rt and new_rt != value["refresh_token"]:
                    fp = _rotate_locked(seat, name, dict(current, refresh_token=new_rt,
                                                         rotated_at=datetime.now(timezone.utc).isoformat()))
                ss.audit({"event": "token_refreshed", "seat": seat, "name": name, "fp": fp})
                try:
                    ttl = max(0, min(int(body.get("expires_in") or 0), 86400))
                except (TypeError, ValueError):
                    ttl = 0
                _CACHE[(seat, name)] = (body["access_token"], now + ttl)
                return body["access_token"]
            if same:                                       # invalid_grant for the token still stored: dead
                ss.audit({"event": "token_dead", "seat": seat, "name": name, "reason": "invalid_grant"})
                _CACHE.pop((seat, name), None)
                dead_value = current
                break
            if current is None:
                raise TokenError(404, "not_connected", f"{name} was revoked")
            # the token changed while we asked: try once more with the new one
    else:
        raise TokenError(502, "refresh_failed", "the token changed twice during the refresh: try again")
    carded = _recard(seat, name, dead_value, now)
    raise TokenError(410, "dead", "the connection is gone (revoked, expired or a password change): "
                     + ("a re-Connect card was filed" if carded else "a re-Connect card is already out (at most one "
                                                                     "per 24 h)"))


def _recard(seat: str, name: str, value: dict, now: float) -> bool:
    """At most one re-Connect card per seat and NAME per 24 h. True when one was filed now."""
    import connect_card as cc
    with ss._lock(LOCK_WAIT_S):
        if now - _events(seat, name)["carded"] < RECARD_S:
            return False
        try:
            rid = cc.request(seat, value.get("provider"), name, list(value.get("scopes") or []),
                             value.get("account") or "", value.get("hd"), client=value["client_ref"].get("name"))
        except Exception as e:  # noqa: BLE001 - the refusal stands; the audit says why no card
            ss.audit({"event": "reconnect_failed", "seat": seat, "name": name,
                      "error": getattr(e, "code", type(e).__name__)})
            return False
        ss.audit({"event": "reconnect_carded", "seat": seat, "name": name, "card_id": rid})
    try:
        from approval_notify import notify
        notify(rid)
    except Exception:  # noqa: BLE001 - the notify backstop re-pushes
        pass
    return True


PENDING_RE = re.compile(r"^\.(?P<fn>[A-Z][A-Z0-9_]{1,63}(?:\.prev)?)\.revoke-pending-[0-9TZ]+-[0-9a-f]{4}$")


def _revoke_at_provider(provider_id, token: str) -> tuple[int, bool]:
    """POST the provider's revoke endpoint with no lock held. (HTTP status (0 = no answer), confirmed).

    Confirmed = the token no longer works at the provider: a 200, or a 400 invalid_token. The 400 is Google's own
    behaviour (RFC 7009 says an invalid token gets a 200), so check any new provider on its own. Google answers it
    for a token that is already dead (a .prev after a re-Connect, or a second token of a grant
    the first revoke already ended). Anything else is unconfirmed and kept aside for the sweep."""
    import connect_providers as cp
    from connect_store import ConnectError
    try:
        provider = cp.get(provider_id)
    except ConnectError:
        return 0, False
    status, body = _http_post()(provider.revoke_url, {"token": token})
    status = int(status or 0)
    body = body if isinstance(body, dict) else {}
    return status, status == 200 or (status == 400 and body.get("error") == "invalid_token")


def _value_of(p) -> dict | None:
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            v = json.loads(f.read().decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return v if isinstance(v, dict) and isinstance(v.get("refresh_token"), str) and v["refresh_token"] else None


def revoke(seat: str, name: str) -> dict:
    """Revoke NAME (and its .prev) at the provider FIRST, with no lock held (fleet lead ruling C). Then, under a short
    lock, per file: a confirmed revoke (200, or 400 invalid_token for a token already dead) DELETES it; an
    unconfirmed one is moved aside (0600, .<file>.revoke-pending-<stamp>-<hex>). All confirmed: audit `revoked`. Any
    unconfirmed: audit `revoke_failed` and raise TokenError revoke_failed; the sweep retries (retry_pending_revokes)
    and deletes on success. Either way the stored NAME is gone for the seat and any
    open Connect card for it is withdrawn. A file that changed meanwhile (a new Connect) is left alone."""
    import connect_card as cc
    if not (ss.SEAT_RE.match(seat or "") and ss.NAME_RE.match(name or "")):
        raise TokenError(400, "bad_name")
    with ss._lock(LOCK_WAIT_S):                           # 1. snapshot (short)
        kinds, _ev = _index(seat, name)
        value = _load_locked(seat, name, kinds)
        d = ss.seat_dir(seat)
        prev = _value_of(d / f"{name}.prev")
    targets = [(name, value)] + ([(name + ".prev", prev)] if prev and prev["refresh_token"] != value["refresh_token"]
                                 else [])
    answers = {fn: _revoke_at_provider(v.get("provider"), v["refresh_token"]) for fn, v in targets}    # 2. network
    statuses = {fn: st for fn, (st, _c) in answers.items()}
    ok = all(c for _st, c in answers.values())
    done = []
    with ss._lock(LOCK_WAIT_S):                           # 3. record (short)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        for fn, v in targets:
            p = d / fn
            aside = d / f".{fn}.revoke-pending-{stamp}-{_secrets.token_hex(2)}"
            confirmed = answers[fn][1]
            now_v = _value_of(p) if p.exists() and not p.is_symlink() else None
            if now_v is None or now_v["refresh_token"] != v["refresh_token"]:
                # gone, or replaced by a new Connect: the file is not ours to touch. An unconfirmed token is still
                # live at the provider, so our copy goes aside for the sweep. (A confirmed one that shared a grant
                # with the new Connect leaves that token dead: its next refresh files a re-Connect card.)
                if not confirmed:
                    ss._write_private(aside, json.dumps(v).encode("utf-8"))
                    done.append(fn)
                continue
            if confirmed:
                p.unlink()
            else:
                os.replace(p, aside)
            done.append(fn)
        if ok and prev and prev["refresh_token"] == value["refresh_token"]:
            (d / f"{name}.prev").unlink(missing_ok=True)     # a .prev copy of the same token: revoked with it
        _CACHE.pop((seat, name), None)
        ss.audit({"event": "revoked" if ok else "revoke_failed", "seat": seat, "name": name, "fp": _fp(value),
                  "provider_status": statuses, "files": done})
    store = ss._store()
    c = store._conn()
    try:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM approval_requests WHERE kind=? AND status='pending' AND from_agent=?",
            [cc.KIND, seat]).fetchall()]
    finally:
        c.close()
    for row in rows:
        spec = cc.spec_of(row)
        if spec is not None and spec["name"] == name:
            store.retire(row["id"], seat, f"{name} was revoked")
    if not ok:
        raise TokenError(502, "revoke_failed", "the provider did not confirm the revoke: the token is kept aside "
                         "(0600) and the sweep retries it; the seat can no longer use it")
    return {"provider_status": statuses, "deleted": done}


def retry_pending_revokes() -> dict:
    """The sweep's retry of revokes the provider did not confirm: each .<file>.revoke-pending-* is POSTed again (no
    lock held) and deleted on success (audit `revoked`, retried true), else kept (audit `revoke_failed`)."""
    root = ss.secrets_root()
    out = {"revoked": [], "failed": []}
    if not ss._real_dir(root):
        return out
    pending = []
    with ss._lock(LOCK_WAIT_S):
        for d in sorted(root.iterdir()):
            if not (ss.SEAT_RE.match(d.name) and ss._real_dir(d)):
                continue
            for p in sorted(d.iterdir()):
                m = PENDING_RE.match(p.name)
                if m and not p.is_symlink():
                    v = _value_of(p)
                    if v is not None:
                        pending.append((d.name, m.group("fn"), p, v))
    for seat, fn, p, v in pending:
        st, confirmed = _revoke_at_provider(v.get("provider"), v["refresh_token"])
        with ss._lock(LOCK_WAIT_S):
            name = fn[:-5] if fn.endswith(".prev") else fn
            if confirmed:
                p.unlink(missing_ok=True)
                out["revoked"].append(f"{seat}/{fn}")
            else:
                out["failed"].append(f"{seat}/{fn}")
            ss.audit({"event": "revoked" if confirmed else "revoke_failed", "seat": seat, "name": name,
                      "fp": _fp(v), "provider_status": {fn: st}, "retried": True})
    return out
