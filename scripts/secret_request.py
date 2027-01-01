#!/usr/bin/env python3
"""Ask the operator for a secret through the dashboard's secure form (never in the chat).

  secret_request.py --from <seat> --name GHL_PASSWORD --kind password|token|api_key|otp|code|other \
      --label "Sign in to GoHighLevel" --purpose "<one line why>" [--fields email,password] \
      [--link-url https://accounts.example.com/... --link-label "Open Google sign-in"]

otp is a digits-only one-time code (the apps open a number pad); code is an alphanumeric one (a sign-in code to
paste). Both are deleted on their first read and after 10 minutes. --link-url puts one button on the form (the page
the code comes from); a URL longer than 60 characters in --label or --purpose is moved there by itself.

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
    ap.add_argument("--link-url", dest="link_url", default=None, metavar="URL",
                    help="one button on the form that opens URL (https; http only for localhost)")
    ap.add_argument("--link-label", dest="link_label", default=None, metavar="WORDS",
                    help="the button's words, at most 60 characters (default 'Open link')")
    args = ap.parse_args(argv)
    from approval import _authorship_guard
    if not _authorship_guard(args.seat):
        return 4
    fields = [f.strip() for f in args.fields.split(",") if f.strip()] or None
    import card_link
    try:
        link = card_link.from_args(args.link_url, args.link_label)
    except card_link.LinkError as e:
        print(f"REFUSED: bad_link: {e}", file=sys.stderr)
        return 2
    try:
        store = ss._store()
        rid = ss.request(args.seat, args.name, args.kind, args.label, args.purpose, fields, store=store, link=link)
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
