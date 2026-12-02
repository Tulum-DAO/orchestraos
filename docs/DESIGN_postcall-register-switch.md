# Post-call → obligations register: the switch (v1, 2026-12-01)

gm ruling msg_88b42fe8: intake-dev's register (#760, `scripts/accountability/`) is THE register.
Post-call stops filing its own per-call questionnaire and becomes a writer + filer on the register.
The register follow-up (owed, exact names, offer rules, owed first reminder) is #761.

## What stays in post-call
- Its own ledger for call status, occurrences, revisions, cross-call dedupe (design §1, §5) and the
  effect machinery (`planned → sent → confirmed`, recovery under the sweep lock). Nothing here moves.
- Extraction, grounding, participants/trust, deadlines: unchanged.

## What changes
1. **Record, don't card.** `pipeline.process` plans one `obl:<call>:<key>` effect per new item
   (after `dedupe.link`) instead of `card:<call>:r<n>:p<k>`. The adapter applies it with
   `ledger.record(...)` on the register for its mode:
   - Live: `ACCOUNTABILITY_DB` (default register). Shadow: `state/postcall/shadow/obligations.db`.
     Shadow never opens the real register; the test fence asserts both paths are under tmp.
   - Mapping: owner `shaw` → `promised`; `participant` → `owed`; `third_party` → not recorded.
     person = resolved counterpart; what = commitment text; by_when = resolved due (ISO, local) or
     None; source=`postcall`, source_ref=`<call_id>#<key>`, ts = call start, excerpt = quote +
     citation, label = `Call: <title>`.
   - offer only when an agent can really act: owner `shaw`, agent_work + seat resolved, trust
     verified (no ⚠). Text: `want <seat|an agent> to <short_offer(work)> <back_by(due)>?`.
     ⚠ items are recorded with no offer: they show in the update, never on a card.
   - match_id: when `dedupe.link` linked the item to an earlier occurrence, pass that occurrence's
     obligation id (the confirmed `obl:` effect's external id).
2. **File from the register.** After the calls, the sweep plans `offer:<obl_id>` for each
   `needing_card(source_prefix="postcall")` row, payload = `card_shape.offer_card(...)`
   (decide-by = 24 h, clamped to the due time). Live files `approval.py request --options "Yes,Not now"`
   with op_key `offer:<obl_id>`; `find()` reads `approval_requests` by op_key; on confirm,
   `mark_offered(obl_id, apr_id)`. Quiet hours: the existing live hold (#757) covers kind `offer`.
3. **Answers.** `apply_submitted` reads answered offer cards: Yes → `mark_handed` + the existing
   `dispatch` effect to the owning seat (`--card <apr>`); Not now → `mark_declined`. Results come
   back through the return contract (owner → intake-dev "obligation <id>: delivered"); post-call's
   own results notice to gm stops for register items.
4. **Reminders** (register rule 4a/4c). `reminders_due(source_prefix="postcall")`: an owed row with
   no card gets its first reminder as its one card (`remind:<obl_id>`, `card_shape.reminder_card`),
   then `mark_offered` + `mark_reminded` once confirmed. A carded row is re-pushed in place once
   `approval.py repush` exists; never a second card. Answers: Done → `mark_done`, Drop it →
   `mark_dropped`, Still open → nothing.
5. **Go-live.** #760, #761 and #757 are merged; this switch next. Cron line MODE=live with
   live_start_ts = switch time; the Osman API-docs call is backfilled (`sweep --backfill <recording dir>`) into the live register
   so its offer is the first live card. A negative first reaction → MODE=shadow, tell gm.

## Review round 1 rulings (fenced Claude reviewer; codex out of credits)
- `POSTCALL_CARDS` defaults to `call`; go-live puts `POSTCALL_CARDS=register` in the cron line, and
  rollback is removing it (plus MODE=shadow).
- A restatement links only to an earlier row that is still open work. A row already done / dropped /
  delivered, or a commitment from before the switch (no `obl:` intent), gets a new row with NO offer:
  never a second card for settled work. A restatement whose earlier row is not recorded yet waits.
- A re-transcribed call restating its own earlier occurrence attaches to that occurrence's row.
- Round 2: a restatement of a SETTLED row (done / dropped / delivered) records nothing at all, so a
  settled owed row is never reminded again; an earlier `obl:` that failed for good counts as "no
  intent" (new row, no offer); a row that closed between plan and record drops the offer. Yes picks
  only an undecided item; each answer is applied on its own and a failure is reported, never blocks
  the rest. A pre-switch owed commitment restated after the switch gets a new owed row (it may
  overlap the old chase task).
- Yes dispatches the item whose offer IS the row's offer; if another source added the offer, the
  row's own offer goes to its owning agent. If nothing can be dispatched, the row is NOT marked
  handed (the sweep reports it).
- A late `mark_offered` for a reminder never reopens a row that is already closed.
- Open (later): a due date moved by a later call does not update the register's `by_when` (needs a
  register setter, intake-dev's); "back by" and decide-by are fixed when the card is planned.

## Tests (red first, fenced)
process() of a fixture call → register rows (promised + owed), no questionnaire; one offer per row;
⚠ item → row without offer; quiet hours hold; Yes → handed + one dispatch; Not now → declined, never
re-carded; re-ingest → no new rows; a second call restating it → evidence attaches; shadow never
touches the live register; reminder once.

## Files and owners
`scripts/postcall/{pipeline,effects,ledger,sweep}.py` + tests (postcall-dev);
`scripts/accountability/*` (intake-dev; changes via its review). No dashboard or API route changes.
