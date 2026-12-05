#!/usr/bin/env python3
"""Ask the operator for a secret through the dashboard's secure form (never in the chat).

  secret_request.py --from <seat> --name GHL_PASSWORD --kind password|token|api_key|otp|other \
      --label "Sign in to GoHighLevel" --purpose "<one line why>" [--fields email,password]

Prints the card id. When the operator submits, the value is written to <data_dir>/secrets/<seat>/<NAME> (one file per
field for a multi-field form: <NAME>_<FIELD>) and you are resumed with "stored as <NAME> ...". Read it with
secret_read.py or secret_store.read() in-process. Never echo it, commit it, put it in argv or mail it."""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import secret_store as ss  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="secret_request.py", description=__doc__.splitlines()[0])
    ap.add_argument("--from", dest="seat", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--kind", required=True, choices=ss.SECRET_KINDS)
    ap.add_argument("--label", required=True)
    ap.add_argument("--purpose", default="")
    ap.add_argument("--fields", default="")
    args = ap.parse_args(argv)
    from approval import _authorship_guard
    if not _authorship_guard(args.seat):
        return 4
    fields = [f.strip() for f in args.fields.split(",") if f.strip()] or None
    try:
        store = ss._store()
        rid = ss.request(args.seat, args.name, args.kind, args.label, args.purpose, fields, store=store)
    except ss.SecretError as e:
        print(f"REFUSED: {e.code}{': ' + e.detail if e.detail else ''}", file=sys.stderr)
        return 2
    try:
        from approval_notify import notify
        notify(rid, store=store)
    except Exception as e:  # noqa: BLE001 - the notify backstop re-pushes
        print(f"[secret_request] notify deferred to backstop: {type(e).__name__}", file=sys.stderr)
    print(rid)
    return 0


if __name__ == "__main__":
    sys.exit(main())
