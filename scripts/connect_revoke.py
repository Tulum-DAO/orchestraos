#!/usr/bin/env python3
"""Revoke a Connect account (One-button Connect).

  connect_revoke.py NAME [--seat <seat>]

The seat's own NAME only. POSTs the provider's revoke endpoint, moves the stored token aside, withdraws any open
Connect card for NAME and audits `revoked` (a fingerprint, never the token). Prints {"revoked": NAME, ...}."""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import oauth_tokens as ot  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="connect_revoke.py")
    ap.add_argument("name")
    ap.add_argument("--seat", default=os.environ.get("AGENT_ID") or os.environ.get("ORCHESTRA_AGENT_ID"))
    args = ap.parse_args(argv)
    if not args.seat:
        print("REFUSED: --seat (or AGENT_ID) is required", file=sys.stderr)
        return 2
    from approval import _caller_identities, _canon
    idents = _caller_identities()
    if idents is not None and _canon(args.seat) not in idents:
        print("REFUSED: a seat revokes only its own tokens", file=sys.stderr)
        return 4
    try:
        out = ot.revoke(args.seat, args.name)
    except ot.TokenError as e:
        print(f"REFUSED: {e.code}{': ' + e.detail if e.detail else ''}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 - never echo an exception text
        print(f"REFUSED: revoke_failed: {type(e).__name__}", file=sys.stderr)
        return 2
    print(json.dumps({"revoked": args.name, **out}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
