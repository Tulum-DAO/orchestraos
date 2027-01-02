# P1.3 development acceptance contract

All names, IDs, source text, clients, accounts and timestamps in `fixtures/cases.json`
are invented. No live database, network call or production resolver is imported.
The corpus is the specification; `resolver_stub.py` intentionally returns
`unimplemented` for every input. Run from the repository root:

```sh
~/.orchestra/scripts/heavy python3 -m unittest discover -s tests/people_resolver -v
```

Expected result: **40 tests, 40 assertion failures, zero errors**, exit 1. These
failures must remain visible; do not mark them expectedFailure or xfail. This
suite is opt-in during design review, not a proposed failing default CI gate.
The API route, actual authorization/screening adapters and shared resolution
implementation are subsequent work owned by the reviewers in the design.

The `FixtureAccess` and `FixtureScreening` objects represent upstream contracts,
not security implementations. Expected output equality checks candidate kinds,
IDs, scores, reasons, verbatim source text, source versions and event-time roles.
Input equality also checks that resolution performs no in-memory rewrite.
Negative cases include inaccessible records/sources, unauthenticated or wrongly
scoped callers, held/unknown/stale evidence and cross-channel/account thread
collisions. A negative response must equal the absent-record response without
exposing whether anything was excluded.

Fixture-only request keys (`caller`, `policy_version`, `never_merge`,
`speaker_candidates`, `obligation_id`, `screen_record_id`) model trusted adapter
context or irrelevant surrounding state. They are not client-set authority.
Production must obtain policy/identity constraints from trusted dependencies.
