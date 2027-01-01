#!/usr/bin/env python3
"""Read a secret the operator stored through the secure form, for a pipe or $(...) only.

  secret_read.py NAME [--field f] [--seat <seat>] [--once]

Refuses when stdout is a terminal, so the value is never shown on a screen. In Python, prefer
secret_store.read(seat, NAME) in-process. A one-time code (kind otp or code) is deleted on its first read, and
refused once it is older than 10 minutes."""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import secret_store as ss  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="secret_read.py")
    ap.add_argument("name")
    ap.add_argument("--field")
    ap.add_argument("--seat", default=os.environ.get("AGENT_ID") or os.environ.get("ORCHESTRA_AGENT_ID"))
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)
    if not args.seat:
        print("REFUSED: --seat (or AGENT_ID) is required", file=sys.stderr)
        return 2
    from approval import _caller_identities, _canon
    idents = _caller_identities()
    if idents is not None and _canon(args.seat) not in idents:
        print("REFUSED: a seat reads only its own secrets", file=sys.stderr)
        return 4
    if sys.stdout.isatty():
        print("REFUSED: stdout is a terminal; pipe it or use $(...), never print a secret", file=sys.stderr)
        return 3
    try:
        v = ss.read(args.seat, args.name, field=args.field, once=True if args.once else None)
    except ss.SecretError as e:
        # A Connect refresh token (kind oauth_refresh) is refused here: connect_token.py hands out an access token.
        print(f"REFUSED: {e.code}" + (f": {e.detail}" if e.code == "oauth_refresh_refused" else ""), file=sys.stderr)
        return 2
    sys.stdout.write(v)
    return 0


if __name__ == "__main__":
    sys.exit(main())
