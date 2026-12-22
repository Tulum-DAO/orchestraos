#!/usr/bin/env python3
"""device_pair.py — the owner pairs their phone as an ADMIN device from the web panel (gm msg_3b38a0a9).

The phone's native "Sign in to Claude" sheet needs a device token that carries `admin` itself (gateway /auth/*,
#978). `orchestra pair` can mint one, but only at a shell on the host. This is the same act from the dashboard,
for the install's owner only:

  * Only a PERSON on an install-admin session mints. The API route checks install admin; this core then refuses
    when its own process chain holds an agent or an agent runtime, or when the HTTP peer the API describes is an
    agent or unknown (watch_gateway._person_caller_refusal, the check reopen-voice uses). No gateway route mints,
    so the fleet bearer, an admin device token (no chains) and the API's own loopback trust never can.
  * Fixed shape: scopes read,approve,message,admin; label ADMIN_PHONE_LABEL; single use; ten minutes.
  * MINT AT REDEEM: the code file holds what to mint and no token (pairing.PairingStore.mint_deferred), and
    /pair/exchange mints the device (redeem_mint). No admin credential exists until the phone redeems, and an
    expired code leaves nothing behind.
  * One live phone: a second live ADMIN_PHONE_LABEL device, or a second live code for it, is refused (409) when
    the code is made AND again when it is redeemed. Revoke the old phone first (the device list).
  * The code is returned once and never logged or mailed. Every mint, redeem and revoke appends one row to
    <data dir>/state/audit/device-pairing.jsonl, never the code or the token.

CLI (the API bridge calls it; stdout is one JSON verdict carrying its HTTP status):
  device_pair.py admin-code --login L [--peer P --forwarded-peer F --forwarded-for X]
  device_pair.py list
  device_pair.py revoke --id D --login L [--peer ...]
"""
import argparse
import fcntl
import json
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

ADMIN_PHONE_LABEL = "shaw-iphone"
ADMIN_PHONE_SCOPES = ("read", "approve", "message", "admin")
MINTED_BY = "web-admin-pair"            # what the device list shows as its issuer; rotation can revoke by it
TTL_S = 600


def data_dir():
    return Path(os.path.expanduser(os.environ.get("ORCHESTRA_DIR") or "~/.orchestra"))   # as the gateway that redeems


def devices():
    from scripts.device_tokens import DeviceStore
    return DeviceStore(data_dir() / "state" / "devices")


def pairing():
    from scripts.pairing import PairingStore
    return PairingStore(data_dir() / "state" / "pairing", ttl_s=TTL_S)


def audit(kind, **fields):
    """One append-only row. Never a code or a token: callers pass only ids, labels and who."""
    p = data_dir() / "state" / "audit" / "device-pairing.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "kind": kind, **fields}
    with open(p, "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


@contextmanager
def _label_lock():
    """Check-then-create for the phone label under one lock: the code path and the redeem path both hold it."""
    d = data_dir() / "state" / "devices"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".admin-phone.lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


def _live_phone(store):
    """The live ADMIN phone: the label AND the admin scope (a read-only device someone else named alike blocks nothing)."""
    return [r for r in store.list() if str(r.get("label") or "").strip() == ADMIN_PHONE_LABEL
            and not r.get("revoked_at") and "admin" in (r.get("scopes") or [])]


def _person_refusal(caller):
    """Why this caller is not a person (watch_gateway._person_caller_refusal), else None."""
    saved = sys.stdout
    try:
        sys.stdout = sys.stderr           # the gateway's import banners must not reach the JSON on stdout
        import watch_gateway as wg
    finally:
        sys.stdout = saved
    return wg._person_caller_refusal(caller)


def _base_url():
    from scripts import public_url
    try:
        from orchestra_cli.settings import load_settings
        settings = load_settings()
    except Exception:  # noqa: BLE001 — no readable config: env/tailscale still work
        settings = None
    config_value = str((((getattr(settings, "raw", None) or {}).get("gateway") or {}).get("public_url")) or "")
    port = getattr(settings, "gateway_port", None) or int(os.environ.get("ORCHESTRA_GATEWAY_PORT") or 8890)
    return public_url.resolve(config_value=config_value, gateway_port=port)


def _when(t=None):
    """Now (or t) in the operator's zone, labelled ("Tue 22 Dec 10:42 ET"); the host's local time if no zone."""
    from datetime import datetime
    t = time.time() if t is None else t
    try:
        from zoneinfo import ZoneInfo
        import limit_event
        tz, label = limit_event.operator_zone()
        return datetime.fromtimestamp(t, ZoneInfo(tz)).strftime("%a %d %b %H:%M ") + label
    except Exception:  # noqa: BLE001
        d = datetime.fromtimestamp(t).astimezone()
        return d.strftime("%a %d %b %H:%M ") + (d.strftime("%Z") or "local")


def paired_text():
    return (f"A new admin phone was paired at {_when()}. Not you? Revoke it in the dashboard: "
            "Settings > Server > Devices.")


def _label_text(label, cap=40):
    """A device label as push text: printable characters only, at most `cap` of them (a label is set by whoever
    minted the device, so it never writes the owner a paragraph)."""
    text = "".join(ch for ch in str(label or "") if ch.isprintable()).strip() or "unnamed"
    return text if len(text) <= cap else text[:cap - 1] + "…"


def revoked_text(label):
    return (f"A device ({_label_text(label)}) was revoked at {_when()}. Not you? Check Settings > Server > Devices "
            "on the dashboard.")


def admin_code(login, caller=None):
    """{status, ...}: 200 {pair_token, expires_at, label, scopes} | 403 not a person | 409 a live phone or code |
    503 no address a phone can reach."""
    who = _person_refusal(caller)
    if who:
        audit("refused", why=who, login=login)
        return {"ok": False, "status": 403, "error": "Only you can pair a phone as admin, from your own session.",
                "why": who}
    found = _base_url()
    if not found.url:
        return {"ok": False, "status": 503, "error": found.problem or "No address a phone can reach."}
    from scripts.pairing import pair_token
    store, codes = devices(), pairing()
    with _label_lock():
        codes.sweep()
        if _live_phone(store):
            return {"ok": False, "status": 409, "error": "A phone is already paired as admin. Revoke it first."}
        if ADMIN_PHONE_LABEL in codes.pending_mints():
            return {"ok": False, "status": 409, "error": "A pairing code for the phone is still open. Use it, or "
                                                         "wait ten minutes."}
        code, expires_at = codes.mint_deferred(found.url, ADMIN_PHONE_LABEL, ADMIN_PHONE_SCOPES, MINTED_BY)
    audit("code", label=ADMIN_PHONE_LABEL, scopes=list(ADMIN_PHONE_SCOPES), login=login,
          expires_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires_at)))
    return {"ok": True, "status": 200, "pair_token": pair_token(code, base_url=found.url),
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires_at)),
            "label": ADMIN_PHONE_LABEL, "scopes": list(ADMIN_PHONE_SCOPES)}


def redeem_mint(got):
    """/pair/exchange for a deferred code: mint its device now. (token, None) or (None, refusal). Only the shape
    this module makes is minted; anything else in a code file is refused."""
    m = got.get("mint") if isinstance(got, dict) else None
    scopes = m.get("scopes") if isinstance(m, dict) else None
    if not isinstance(m, dict) or m.get("label") != ADMIN_PHONE_LABEL or m.get("minted_by") != MINTED_BY \
            or not isinstance(scopes, list) or tuple(scopes) != ADMIN_PHONE_SCOPES:
        return None, "pairing failed"
    store = devices()
    with _label_lock():
        if _live_phone(store):
            audit("redeem_refused", label=ADMIN_PHONE_LABEL, why="a live phone already holds the label")
            return None, "A phone is already paired as admin. Revoke it first."
        device_id, token = store.mint(ADMIN_PHONE_LABEL, ADMIN_PHONE_SCOPES, minted_by=MINTED_BY)
    audit("redeem", label=ADMIN_PHONE_LABEL, device_id=device_id)
    return token, None


def list_devices():
    """Every device, newest first, with no token material (DeviceStore.list drops the hash)."""
    return {"ok": True, "status": 200, "devices": [
        {k: r.get(k) for k in ("id", "label", "scopes", "minted_by", "created_at", "last_seen_at", "revoked_at")}
        for r in devices().list()]}


def revoke(device_id, login, caller=None):
    who = _person_refusal(caller)
    if who:
        audit("refused", why=who, login=login, device_id=str(device_id))
        return {"ok": False, "status": 403, "error": "Only you can revoke a device, from your own session.",
                "why": who}
    from scripts.device_tokens import LEGACY_LABEL
    rec = next((r for r in devices().list() if r.get("id") == device_id), None)
    if rec is None:
        return {"ok": False, "status": 404, "error": "No such device."}
    if rec.get("label") == LEGACY_LABEL:
        return {"ok": False, "status": 403, "error": "The fleet key is rotated on the host, not revoked here."}
    if not devices().revoke(device_id):
        return {"ok": False, "status": 409, "error": "Already revoked."}
    audit("revoke", device_id=device_id, label=rec.get("label"), login=login)
    # The receipt is the gateway's (POST /device/revoked, asked by the API after this 200): pushes sign in the one
    # process that caches the APNs provider token, and a slow APNs never holds this answer.
    return {"ok": True, "status": 200, "id": device_id, "revoked": True}


def _peer_caller(args):
    if not args.peer:
        return None
    import answer_caller
    return answer_caller.of_peer_spec(args.peer, forwarded_peer=args.forwarded_peer, forwarded_for=args.forwarded_for)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="device_pair.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("admin-code", "revoke"):
        p = sub.add_parser(name)
        p.add_argument("--login", default="", help="the person's login on the install (audit only)")
        p.add_argument("--peer", default=None, help=argparse.SUPPRESS)
        p.add_argument("--forwarded-peer", dest="forwarded_peer", default=None, help=argparse.SUPPRESS)
        p.add_argument("--forwarded-for", dest="forwarded_for", default=None, help=argparse.SUPPRESS)
        if name == "revoke":
            p.add_argument("--id", required=True)
    sub.add_parser("list")
    args = ap.parse_args(argv)
    if args.cmd == "admin-code":
        out = admin_code(args.login, caller=lambda: _peer_caller(args))
    elif args.cmd == "revoke":
        out = revoke(args.id, args.login, caller=lambda: _peer_caller(args))
    else:
        out = list_devices()
    print(json.dumps(out, default=str))
    return 0 if out.get("ok") else 4


if __name__ == "__main__":
    sys.exit(main())
