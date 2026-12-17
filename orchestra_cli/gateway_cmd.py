"""`orchestra gateway`: the gateway providers (scripts/gateway_providers.py), read only.

  orchestra gateway list [--json]    each provider's endpoint, free-tier models and quotas, and this install's accounts
  orchestra gateway check [--json]   exit 1 when the catalog or the accounts file is refused (every reason printed)
"""
from __future__ import annotations


def add_parser(sub) -> None:
    g = sub.add_parser("gateway", help="gateway providers (API-key endpoints with a daily free quota): list or check")
    gsub = g.add_subparsers(dest="gateway_cmd", required=True)
    for name, help_ in (("list", "providers, their free-tier models and quotas, and this install's accounts"),
                        ("check", "validate the catalog and the accounts file; exit 1 with every reason when refused")):
        s = gsub.add_parser(name, help=help_)
        s.add_argument("--json", action="store_true")


def cmd_gateway(ns) -> int:
    from scripts import gateway_providers as GP
    return GP.run(ns.gateway_cmd, ns.json)
