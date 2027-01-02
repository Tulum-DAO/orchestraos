# Obligations ledger (accountability)

One register of every obligation the owner made or was asked for, across calls, messages and
email. Code: `scripts/accountability/ledger.py` (rows) and `scripts/accountability/card_shape.py`
(the shared offer-first card). Owner of the module: intake-dev. Contract: gm v2, 2026-12-01.

## The rules (no quota anywhere)

1. **One row per obligation**: person, what, by when, promised|asked, owning agent, evidence
   from every source. The open list is the tracking; briefings and "give me my update" read it.
2. **A card only when an agent can really act** (`offer` set). No offer means no card; the row
   still shows in the update.
3. **One card per obligation, ever.** A second source of the same obligation attaches its
   evidence to the existing row (and its open card). Every attach is logged (`attach_log`).
4. **Quiet hours 22:00-07:30 local hold a card until morning.** They never drop or cap one.
4a. **Overdue re-pushes the SAME card** in place ("still open: ..."), once at overdue, then no
   more often than every 3 days, while it is the owner's move (offered / declined); it also
   leads the daily update. Never a second card row. (`reminders_due` / `mark_reminded`.)
4b. **Work and personal both count.** Every row has `kind` work|personal; the daily update
   groups them (`render_update`, CLI `update`). Personal rows get an offer card only where an
   agent can really act (draft a reply, book, look something up).
4c. **Three directions.** `promised` (the owner said they would), `asked` (someone asked the
   owner), `owed` (someone owes the owner). An `owed` row never gets an offer and never merges with
   the owner's own rows (not even by `match_id`). Its first overdue reminder IS its one card: the
   filer files `card_shape.reminder_card(...)` (op_key `remind:<id>`), stores it with
   `mark_offered(id, card)` and `mark_reminded(id)`; later reminders re-push that card like 4a.
   `reminders_due(..., source_prefix=)` keeps one filer per row, as `needing_card` does.
4d. **Names match exactly.** A bare first name ("Quinn") never joins a full name ("Quinn Lee") by
   similarity; a writer that knows they are the same person passes `match_id`.
4e. **Filing order:** `needing_card()` returns promised before asked, a deliverable (draft, send,
   write, review, ...) before other work, dated before undated.
4f. **Offer wording helpers:** `card_shape.back_by(due_ts, now=, tz=)` is two hours before the due
   time and never a time already past ("within 2 hours" instead); `card_shape.short_offer(work)`
   drops a "for <owner>" tail (`OWNER_NAMES`, read at call time, whole name only), then a trailing
   parenthetical.
5. **Yes hands the work to the owning agent by mail.** The agent returns the finished work; a
   result card brings it to the owner, with the reply to the sender when a message spawned it.
   Nothing acts as the owner.

## API (paths come from the environment at call time)

`ACCOUNTABILITY_DB` (default `~/.orchestra/state/accountability/obligations.db`, 0600 in 0700).

```python
from accountability import ledger, card_shape

r = ledger.record(person="Osman Khan", what="draft the API documentation", direction="promised",
                  source="postcall", source_ref="call-<id>#<n>", ts=..., excerpt="<real text>",
                  by_when="2026-12-02", owning_agent="gm", kind="work",   # or "personal"
                  offer="want an agent to draft the API docs by Tue?",   # None = no agent can act
                  match_id=None)            # pass a known row id when your extractor saw a match
# -> {"id": "obl_...", "attached": bool, "new_evidence": bool}

for row in ledger.needing_card(source_prefix="postcall"):  # open, offer set, never carded, first seen here
    c = card_shape.offer_card(row, ledger.evidence(row["id"]), decide_by=..., tz=...)
    # file c["question"] / c["summary"] / c["options"] via approval.py, then:
    ledger.mark_offered(row["id"], card_id)
```

Lifecycle: `open -> offered -> handed -> delivered [-> reply_offered] -> done`; `declined` (Not now: stays on the
list, never re-carded) and `dropped`. Setters: `mark_offered / mark_declined / mark_handed /
mark_delivered / mark_reply_offered / mark_done / mark_dropped`. Lookups: `get`, `by_card` (offer or result card),
`open_obligations`, `needing_card`, `evidence`, `attach_log`. CLI: `python3 -m accountability.ledger list|update` (update = the grouped daily view).

Before filing, one writer per source should call `needing_card()` only from its own filing loop;
`source_ref` is globally unique, so a sighting recorded twice is a no-op.

## Privacy

`what` and `offer` are short paraphrases any reader may show. `evidence.excerpt` holds the real
message or transcript text. Its readers, and no others:

- the owner's own cards (offer and result);
- the brief file handed to the owning agent when the owner says yes (0600, never quoted into other mail);
- friday's read-only peer API (decision 2026-12-19, card qnr_854f8242: the owner answered "Everything", so
  friday reads every row, card, gist and excerpt, intake and postcall included, capped at 2,000 chars, on a
  scoped token). This supersedes "excerpts never leave peer_api". Grok Bot gets the same read only as the
  owner's own bot principal, never a client bot, and only once per-bot isolation on the shared bot VM is
  proven; until then the Grok Bot read leg is held.

Still excluded from every reader other than the owner's own cards until the owner lifts them: anything
under the private-app marker, voice-assistant calls, and personal post-call recordings.

A personal post-call recording is a test on the stored value: an evidence row with `source='postcall'`
whose `source_category` is not a call category, that is `fragment`, `media`, `ad`, or NULL (Pocket gave
none). Pocket's meta.json has no "personal" category: the values seen are call-external, call-internal,
call-prospect, call-client, pitch-inbound, fragment, media, ad and none. Postcall writes every row as
`kind='work'`, so `kind` cannot carry it.

## Schema

`obligations(id, person, person_key, what, direction promised|asked|owed, kind, by_when, owning_agent, offer, status,
card_id, result_card_id, result_ref, last_reminded_at, created_at, updated_at)` (a register made
before `owed` is rebuilt in place on first connect, keeping every row and column);
`evidence(obligation_id, source, source_ref UNIQUE, sender, label, ts, excerpt, added_at, source_category)`;
`attach_log(obligation_id, source, source_ref, method explicit|similarity, score, at)`.

## Return contract (binding fleet-wide, gm 2026-12-01)

An agent handed an obligation replies to intake-dev with subject `obligation <obligation_id>: delivered`
and a body of: the path/link to the finished work, a 2-line summary, and (if a message spawned it)
a proposed reply text for the sender. intake-dev files ONE result card: the work and the exact reply,
options `Send this reply / Edit / Not now` once a send path is armed (one send per tap, never auto),
`Got it / Edit / Not now` until then (the owner sends the text themselves).

## dispatch_attempt v1 (ARTURO-V3 P0.4, 2027-01-02)

The register owns the schema; `accountability/dispatch.py` (postcall-dev) owns every read and write of the rows.
Contract agreed in the P0.4 thread (msg_c50703c9) and named in `docs/DESIGN_p04-dispatch-receipts.md`.

- `obligations.revision INTEGER NOT NULL DEFAULT 0` is the ask's version. Only `ledger.revise(oid, why)` bumps it,
  for a changed deliverable or ask. A moved date is not a new ask: `update_due` never revises, so accepted work keeps
  going and dispatch sends the same recipient a due-change notice (postcall's duenote pattern). Housekeeping never
  bumps it either: alias moves, wording repairs, and `record()` filling an empty by-when.
- `dispatch_attempt` has these columns:
  - `attempt_id`, `obligation_id`, `revision`, `job_id`, `source`, `recipient`
  - `state`, `seq`, `msg_id`, `dispatched_at` (the dispatch message was recorded), `receipt_at` (bus delivery stamp),
    `due_sent` (the by-when the recipient was last told; dispatch's own sweep sends a due-change notice when the
    row's by-when differs, outside any ledger transaction)
  - `accepted_at`, `accepted_by`, `rejected_at`, `reason`, `result_ref`, `delivered_at`
  - `verified_at`, `verify_ok`, `verify_evidence`, `reply_seen`, `created_at`, `updated_at`
  - a unique partial index: one live attempt per (obligation, revision)
- Hooks, each inside the writer's own transaction through `dispatch.end_live(con, oid, to, reason)`:

  | hook | live attempts become | reason |
  |---|---|---|
  | `merge_in` (and `merge`), on the dup | superseded | `merged_into:<id>` |
  | `mark_done` | cancelled | `row_done` |
  | `mark_dropped` | cancelled | `row_dropped` |
  | `mark_delivered` (intake's `--deliver`) | cancelled | `row_delivered` |
  | `reassign`, only when the owning seat changes | cancelled | `reassigned:<seat>` |
  | `revise` | superseded | `revised:<n>:<why>` |

  Until `dispatch.py` exists the hooks do nothing (no attempt can exist yet). Once it is on main, the import in
  `_end_live` becomes unconditional, so a broken module fails loudly. `mark_delivered`'s cancel holds until
  intake's `--deliver` goes through the attempt itself (after the `_hand` switch).
- Placement: connect() adds the column and the table to a live register on first open. That is a runtime change,
  so it reaches intake, postcall and the gateway only with the P0 phase card.
