# One correlated dispatch and return path (ARTURO-V3 P0.4; R31, R32)

## Faults being fixed

1. A row can be marked `handed` before any dispatch message exists. Nothing records acceptance (R31).
2. Postcall's dispatch says "reply to intake-dev". Postcall's `collect_replies` reads mail sent to postcall-dev. `record_result` writes only postcall's own tables, never `obligations`. Intake's delivered path runs from a CLI that the seat runs by hand after reading its mail (R32).

## Shape

- There is one register table, `dispatch_attempt`, in obligations.db, behind `scripts/accountability/dispatch.py`.
  - intake-dev owns the module and the schema; postcall writes only through its functions.
  - Postcall's `commitments` and `results` become a reconciled view, read from attempts.
- The recipient answers on the dispatch message itself (`msg_store.py reply --message-id <dispatch id>`, from #1095). The reply carries `parent_id = dispatch id`.
  - One collector, `dispatch.collect`, reads those replies for both sources.
  - No mailbox is named in the body, so no inbox can be the wrong one.

## Table

```
dispatch_attempt(
  attempt_id TEXT PRIMARY KEY,     -- att_<sha1(obligation|revision|recipient|n)[:12]>
  obligation_id TEXT NOT NULL, revision TEXT NOT NULL,   -- revision = fp(person, what, by_when) at queue time
  job_id TEXT, source TEXT NOT NULL,                     -- 'postcall' | 'intake'
  recipient TEXT NOT NULL, state TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0,
  msg_id TEXT, receipt_at INTEGER,                       -- dispatch message id; bus delivered_at
  accepted_at INTEGER, accepted_by TEXT, rejected_at INTEGER, reason TEXT,
  result_ref TEXT, delivered_at INTEGER, verified_at INTEGER, verify_ok INTEGER, verify_evidence TEXT,
  reply_seen TEXT NOT NULL DEFAULT '[]',                 -- reply message ids already applied (idempotent)
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)
UNIQUE INDEX one_live ON dispatch_attempt(obligation_id, revision)
  WHERE state IN ('queued','dispatched','accepted','in_progress','blocked','delivered','verified')
```

## Transitions (guarded: `UPDATE ... WHERE attempt_id=? AND state IN (expect) AND seq=?`; `seq` +1 on every move)

| from | to | trigger |
|---|---|---|
| queued | dispatched | message sent, or found on the bus by its `[dispatch <attempt_id>]` tag (crash recovery) |
| queued | cancelled / superseded | hand-off withdrawn / row revised |
| dispatched | accepted | recipient's reply `accept` |
| dispatched | rejected | recipient's reply `reject[: reason]` |
| dispatched | failed | bus status failed/dead_letter, or the message is in another mailbox (`wrong_mailbox`) |
| dispatched, accepted, in_progress, blocked | superseded / cancelled | row revised / withdrawn |
| accepted | in_progress / blocked | `progress` / `blocked[: reason]` |
| in_progress, blocked | in_progress / blocked | the same verbs |
| accepted, in_progress, blocked | delivered | `delivered <pointer>`: writes the register result once |
| accepted, in_progress, blocked | failed | `failed[: reason]` |
| delivered | verified / failed | verifier outcome (the P4.1 verifier later; `verify()` now) |
| rejected, failed, cancelled, superseded, verified | (none) | final |

- Only the recipient's replies count. Each reply id is applied once.
- A reply to a final or superseded attempt is stale: it is recorded as seen and moves nothing.
- The register row is handed at `dispatched`, when the message exists. It is delivered at `delivered`, through `ledger.mark_delivered`, and only when the attempt's revision is still the row's.
- A new attempt for the same revision is possible only after the live one ends rejected, failed or cancelled.

## Interface (postcall and intake both call these; no raw SQL outside the module)

`queue(oid, *, recipient, source, job_id=None, now)`, `send_pending(transport, *, sender, now)`, `collect(transport, *, sender, now)`, `transition(attempt_id, to, *, expect, seq, now, **fields)`, `revise(oid, *, now)`, `verify(attempt_id, *, ok, evidence, now)`, `attempts(oid)`, `results(oid)`, plus `StaleTransition` and `TRANSITIONS`.

`MsgStoreTransport(db_path, priority)` implements these calls over msg_store:
- `send`
- `find(sender, tag)`: reconcile before any resend
- `get(msg_id)`: receipt and mailbox
- `replies(msg_id)`: `parent_id = msg_id`

## Integration after P0.3

- **Postcall:**
  - `pipeline` queues an attempt where it now plans a dispatch.
  - `effects._send_dispatch` becomes `send_pending`, with the body asking for accept, reject or delivered on the message.
  - `collect_replies` and `record_result` read `dispatch.collect` / `results`.
- **Intake:** `_hand` calls `queue` + `send_pending` instead of mail-then-`mark_handed`. The `--deliver` CLI stays for the result card; it reads the attempt's `result_ref`.

## Rollback

Revert the PR. The table is additive and nothing reads it on main before the switch. Dropping it is not needed.
