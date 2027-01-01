#!/usr/bin/env python3
"""An access token for a Connect account, for a pipe or $(...) only (One-button Connect).

  connect_token.py NAME [--seat <seat>]

The seat's own NAME only, and never to a terminal (secret_read.py's rules). oauth_tokens.py refreshes under the
secret store's lock; the refresh token itself is never printed or read raw. A dead connection (revoked, expired, a
password change) is refused with exit 5, and at most one re-Connect card per NAME per 24 h is filed for the operator."""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import oauth_tokens as ot  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="connect_token.py")
    ap.add_argument("name")
    ap.add_argument("--seat", default=os.environ.get("AGENT_ID") or os.environ.get("ORCHESTRA_AGENT_ID"))
    args = ap.parse_args(argv)
    if not args.seat:
        print("REFUSED: --seat (or AGENT_ID) is required", file=sys.stderr)
        return 2
    from approval import _caller_identities, _canon
    idents = _caller_identities()
    if idents is not None and _canon(args.seat) not in idents:
        print("REFUSED: a seat gets only its own tokens", file=sys.stderr)
        return 4
    if sys.stdout.isatty():
        print("REFUSED: stdout is a terminal; pipe it or use $(...), never print a token", file=sys.stderr)
        return 3
    try:
        tok = ot.access_token(args.seat, args.name)
    except ot.TokenError as e:
        print(f"REFUSED: {e.code}{': ' + e.detail if e.detail else ''}", file=sys.stderr)
        return 5 if e.code == "dead" else 2
    except Exception as e:  # noqa: BLE001 - never echo an exception text
        print(f"REFUSED: token_failed: {type(e).__name__}", file=sys.stderr)
        return 2
    sys.stdout.write(tok)
    return 0


if __name__ == "__main__":
    sys.exit(main())
