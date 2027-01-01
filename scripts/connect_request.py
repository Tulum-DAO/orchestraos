#!/usr/bin/env python3
"""Ask the operator to connect an account (One-button Connect): a card with one Connect button. The operator signs
in with the provider in the app's system sign-in sheet (or a browser on the tailnet), and the refresh token lands in
the secret store by reference. It never travels through the chat, mail, a card, a log, argv or an error.

  connect_request.py --from <seat> --provider google --name GMAIL_TOKEN_A --scopes gmail.readonly \
      --account reader@example.com (--hd example.com | --consumer) [--client GOOGLE_CLIENT_A] [--label "..."]

--account is the ONE account the sign-in must be (the id_token's email is checked against it); --hd the Workspace
domain the token must carry, or --consumer for an account with none. --client names this install's own OAuth client
in the secret store (see connect_providers.py); it defaults to providers.<id>.client_name in state/connect.json.

Prints the card id. When the operator connects, you are resumed with "connected Google as <NAME> ...". Get an access
token with connect_token.py <NAME>; the refresh token itself is never read."""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import connect_card as cc  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="connect_request.py", description=__doc__.splitlines()[0])
    ap.add_argument("--from", dest="seat", required=True)
    ap.add_argument("--provider", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--scopes", required=True, help="comma-separated short names, e.g. gmail.readonly")
    ap.add_argument("--account", required=True)
    dom = ap.add_mutually_exclusive_group(required=True)
    dom.add_argument("--hd", default=None, help="the Workspace domain the account must be in")
    dom.add_argument("--consumer", action="store_true", help="an account with no Workspace domain")
    ap.add_argument("--client", default=None, help="the OAuth client NAME in the secret store")
    ap.add_argument("--label", default=None)
    args = ap.parse_args(argv)
    from approval import _authorship_guard
    if not _authorship_guard(args.seat):
        return 4
    scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
    try:
        import secret_store as ss
        store = ss._store()
        rid = cc.request(args.seat, args.provider, args.name, scopes, args.account,
                         None if args.consumer else args.hd, client=args.client, store=store, label=args.label)
    except cc.CardError as e:
        print(f"REFUSED: {e.code}{': ' + e.detail if e.detail else ''}", file=sys.stderr)
        return 2
    try:
        from approval_notify import notify
        notify(rid, store=store)
    except Exception as e:  # noqa: BLE001 - the notify backstop re-pushes
        print(f"[connect_request] notify deferred to backstop: {type(e).__name__}", file=sys.stderr)
    print(rid)
    return 0


if __name__ == "__main__":
    sys.exit(main())
