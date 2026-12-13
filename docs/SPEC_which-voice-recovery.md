# Spec v4: failed_final alarm + "which voice is you?" recovery

Status: v4 for gm (GO msg_fa27042b, 2026-12-13). Nothing is built yet. v1 got SPEC-BLOCK from codex (r1);
every finding is answered in "Changes from v1" at the end.

## Why
A diarized call that has items fails with `AttributionError` when the extractor cannot prove which label
is Shaw. After 3 tries it goes `failed_final`, and then nobody is told and no card is made. There are 8 such
calls (12-01 to 12-13).

Shaw's rule: Shaw is a speaker in every recording. So the question is always WHICH voice is Shaw, never
whether he is there.

## What the 8 calls show (measured, read-only)
| call | labels (turns) | what went wrong |
|---|---|---|
| 1e8019dd 12-01 | SPEAKER_00 (15), NamedA (25), SPEAKER_02 (15) | two generic labels, no self-intro |
| d0c0972c 12-08 | WrongName1 (71), NamedB (71) | a Pocket name for a person only talked ABOUT on the call; no generic label |
| c7729c1b 12-09 | SPEAKER_00 (273), NamedB (9), SPEAKER_02 (264) | two generic labels |
| 8b77a0b7 12-09 | WrongName1 (133), SPEAKER_01 (132) | a Pocket name for a person only talked ABOUT on the call |
| 95902c68 12-10 | OwnerFullName (38), NamedC (37), SPEAKER_02 (65), SPEAKER_03 (64) | Shaw is probably split across his named label plus a generic one |
| be49c13e 12-11 | SPEAKER_00 (10), NamedD (9), SPEAKER_02 (1 long turn) | two generic labels |
| 7475394a 12-11 | SPEAKER_00 (128), NamedE (119), SPEAKER_02 (9) | two generic labels |
| 16020fc3 12-13 | WrongName2 (36), WrongName3 (35) | both labels named; one of the names must be wrong, since Shaw is always a speaker |

All 8 are **first-ingest** failures, measured: revision 0, card_hash NULL, 0 effects for the call.

Two facts drive the design:
1. **Pocket's speaker names can be wrong.** "Sean" is a person talked about in two of these calls, never a
   speaker (Shaw, 2026-12-13). A name is not a voice, and the card never guesses which voice is Shaw.
2. **Shaw can be split across two labels.** The answer has to allow more than one label.

## Scope
v1 covers first-ingest attribution failures: the call has no planned effects. A call that fails at a later
revision, after it already had cards, is NOT auto-recovered. The alarm reports it and postcall-dev
handles it by hand. That keeps the revision, page-id and commitment-reconcile machinery untouched.

## (b) Recovery path

### 1. Elimination: only with proof bound to this recording
No card is needed only when every label except one is **bound in this recording** to a person who is
not Shaw:
- **bound** = in that label's own turn the speaker introduces themself by that name ("this is X", "I'm X",
  "my name is X", "X here"). Being addressed by name does NOT count: who answers next is not proof of who
  was addressed (codex r2 #1);
- the name is not one of Shaw's configured names, and not a near-name of them (edit distance ≤ 2 after
  phonetic normalisation);
- the remaining label is not bound to anyone.

A Pocket name, a calendar attendee or a register contact alone is NOT proof: Pocket can put a real
attendee's name on Shaw (codex r1 #1).

The existing `_shaw_by_elimination`, which trusts any Pocket-named label today, gets the same binding
requirement. Red test first: [Shaw as an attendee's name] + [the attendee as SPEAKER_01] must NOT
eliminate.

### 2. Otherwise: ask Shaw, one question per call, batched into one card
**Planned by the sweep** when a first-ingest call goes `failed_final` with error kind `attribution`, so it
doesn't depend on the postcall-dev seat. It is NOT a menu card per call. Per gm (msg_2700b654), Shaw gets one
push for a batch, so every voice question planned in one sweep goes out as ONE questionnaire:
- one menu question per call;
- effect kind `voiceq`, effect_id `voiceq:<first call_id>:<hash8 of the sorted (call_id, content_hash) list>`;
- `Live.find` looks the questionnaire up by op_key = effect_id, any status, so a replay never sends twice;
- the ledger's quiet-hours gate (`ledger.py:477`) is extended to `voiceq`. CONFIRMED 2026-12-13: the notify
  layer's own quiet hours are NOT configured (`notify_policy.load_prefs` has no `quiet_hours` for the install
  user), so the ledger gate is the only real hold. A batch planned overnight stays one questionnaire and goes
  out at the first sweep after 07:30: one push;
- a normal day with one failed call is one questionnaire with one question; the backlog of 8 is one
  questionnaire with 8 questions.

**Send-time check (codex r3 new-1):** right before sending, each question's call is re-checked. It must
still be `failed_final` with error kind `attribution`, at the same content hash, with no effects of its own.
- A call that no longer qualifies is left out of the questionnaire, and its request becomes `obsolete` in
  the same transaction.
- If every call in the batch is left out, the effect is marked obsolete (`ledger.obsolete`) and nothing is
  sent.
- The question list is rebuilt from what remains, and its mapping is re-stored before the send.

**Shape:**
- **Title:** `Which voice is you? <call title>` for one call, `<n> calls need you to pick your voice` for
  more.
- **Summary:** opens with the Decide-by line: `Decide by: <+24 h Shaw-local> · If no answer: nothing from
  these calls reaches your list · Cost of waiting: <n> possible items stay untracked`. n = candidate items
  from the failed extractions, labelled "possible", since grounding and dedupe can reduce them.
- **Each question:**
  - **Prompt:** `<call title>, <day> <time> local · <k> possible items`.
  - **Menu options:** one per label, numbered and ordered by share of words.
  - **Option label:** `1. Voice A`, `2. Voice B`, … for generic labels. A label Pocket named reads
    `2. Pocket labelled this "<name>"`, shown neutrally in the same order, never put first or marked as
    likely (Shaw, gm msg_09161c73).
  - **Option detail:** up to 2 verbatim quotes, at most 140 characters each, from that label's two longest
    distinct turns (one if it has one turn), plus its share of words (a character count of its turns).
  - **Last option:** a free-text write-in (`input_kind: free_text`, "More than one, or a correction"), for
    "1 and 3".
- **Labels:** all labels are shown up to 6. Above 6, the top 5 are shown and the rest can be named in the
  write-in. None of the 8 calls has more than 4.
- There is no "not in this call" option.
- **Clips:** quotes only, per gm.
- **Pocket names are untrusted.** A Pocket label name that also appears in the transcript as someone talked
  ABOUT is a known misattribution pattern ("Sean" is discussed in those calls, never on them, Shaw
  12-13). Such a label is shown neutrally and never counts as a bound person (section 1 needs a self-intro
  in that label's own turn anyway). Fixtures copy the two "Sean" calls' pattern.

### 3. Apply the answer and re-run the call
New table in the post-call ledger:
```
voice_requests(call_id, content_hash, effect_id /* the voiceq batch */, q_n, card_id,
               options_json /* {option n: label} as shown */, all_labels_json, candidates INT,
               state /* planned|sent|applied|applied_empty|stale|obsolete|unresolved|unanswered */,
               labels_json /* Shaw's labels once applied */, last_error, created_at, updated_at,
               PRIMARY KEY (call_id, content_hash))
```
- **New sweep step `apply_voice_answers`**, run before calls are processed and in both register and call
  mode. It reads each sent questionnaire through a NEW adapter method `voice_answers(qid) -> (status, {n:
  (option_n, answer_text, final)})`. `card_answers` and `request_answer` stay unchanged (codex r2 new-2). It
  applies only once the questionnaire is submitted. An error while reading or applying is written to
  `last_error`, never swallowed.
  - An **option answer** maps through the stored options_json, never through today's labels.
  - A **write-in** is applied only when every part maps unambiguously to a label in all_labels_json: by its
    shown number ("1 and 3", "1,3", "1 & 3") or by an exact label name. Anything else becomes `unresolved`.
  - A **question left blank** in a submitted questionnaire becomes `unanswered`. Both outcomes go to the
    alarm.
  - **Stale guard:** if the call's current content hash differs from the request's, the answer is not
    applied and the request becomes `stale`. A replacement is planned only if the call is still eligible
    (section 2 send-time rule).
  - **Obsolete on success:** when a call with an open request processes successfully by any path, its
    request becomes `obsolete`. Before the send, the send-time check drops it from the batch; after the send,
    its answer is ignored. A questionnaire whose questions are all obsolete before Shaw submits is
    retired (the existing `retire` effect), reason "no longer needed". Shaw is never asked about a call that
    is already tracked.
  - Once applied, the questionnaire is acked with the existing `qack` effect.
- **One transaction** in the ledger: set labels_json + state=applied, write the qack intent, and reset the
  call: status pending, attempts 0, last_error NULL, content_hash unchanged. Revision stays 0, because no
  card was ever planned (first-ingest scope), so `card_revision` and `_plan_page` see a clean call. A replay
  finds state=applied and does nothing.
- `process()` is unchanged. Re-entry comes only from that reset. After it, the normal 3-try ceiling applies
  again, and a recovered call that fails 3 more times is reported by the alarm.
- **Recovered but empty:** if the re-run ends `no_card` while items were dropped, the request becomes
  `applied_empty` and is alarmed.
- **Overrides are bound to the transcript (codex r3 NEW).** Every override lookup is by `(call_id,
  current content_hash)`, and so is the extractor hint. An override applied at hash A never authorizes
  labels at hash B. A re-diarized call with no override for its new hash goes through the normal path; if
  that fails attribution it gets a new question. Red test: answer SPEAKER_00 at A, then re-diarize to B
  where SPEAKER_00 is the counterpart. The counterpart's promise must NOT become Shaw's.

### 4. One voice set, everywhere
- **New `voices.resolve(call, raw, override)`** returns Shaw's labels and how they were proven:
  `override`, `named`, `self_intro` or `bound_elimination`.
- `extract.ground`, `participants.resolve` and `apply_trust` all take this one set. When an override
  exists it replaces the configured-name inference; today `shaw_voices` ignores generic labels whenever a
  named Shaw label exists, which is wrong for the split-voice call (codex r1 #2).
- **Quote-to-speaker checks stay.** An item is Shaw's only if its quote sits in a turn of one of Shaw's
  labels, and a participant's only if it sits in a turn of another label. The extractor gets the hint
  "Shaw is labels X, Y", but the check is what decides.
- An item the check drops for an owner/speaker conflict is counted in the call's result rather than
  dropped silently.
- **Ambiguous quotes:** a new `extract.locate_all` uses exactly the same normalisation as `locate_quote`
  (case, punctuation, whitespace). If an item's quote matches in turns of two different labels, the item is
  dropped and counted, since `locate_quote` takes the first match (codex r2 #10a). This applies to every
  call. It is rare, and today it silently mis-assigns.

### 5. Trust: unchanged values
The voice answer proves WHO Shaw is, not each commitment. Items keep the trust they get today: `inferred`
for a diarized call whose Shaw label is proven, the same as a self-intro call, plus counterpart
verification as today. There is no new `confirmed` value, so `dedupe` (auto-link only on `verified`),
`card` and `pipeline` behave exactly as for any proven call (codex r1 #5). The voice card id goes on each
register evidence line the call produces, for audit.

## (a) Daily alarm
- Runs inside the sweep at the first run after 08:00 owner-local, deduplicated by a `meta` key
  `alarm_date`, so it fires once a day even across replays.
- It counts:
  1. `failed_final` calls with no `voice_requests` row in sent/applied (non-attribution errors land here);
  2. requests that are `unresolved` (write-ins the sweep could not parse) or `unanswered` (left blank on a
     submitted questionnaire);
  3. **answered but not applied:** the questionnaire is submitted, but the request is still `sent` more than
     15 minutes later, or carries a `last_error` (codex r2 #9);
  4. calls that were recovered and then failed again, and requests that ended `applied_empty`;
  5. effects of any kind that went `failed` since the last alarm (card-send failures live here, not in
     `failed_final`).
- If any count is above 0: one mail to postcall-dev with the ids and errors, and one line to gm
  (`postcall: <n> need a hand: <short list>`). Silent at 0.
- Failure metadata: `calls` gets an `error_kind` column (`attribution` | `extractor` | `other`) written
  where the error is caught (pipeline.py:73 today stores only `str(e)`). The candidate count is stored on
  the voice request at failure time.

## Backlog: the 8 calls
The 8 have no stored error kind or candidate count, because `process()` skips them before extraction
(codex r2 #8). So a one-shot backfill, run after the merge, does this for each call, oldest first:
- re-runs the extractor once and ground() on the unchanged transcript;
- records error_kind and the real candidate count from that run, with no invented numbers;
- if the run still fails attribution, plans a voice request;
- if it now succeeds (a self-intro found this time), lets the call process normally;
- if it returns no items, marks the call `no_card`, with no card.

Pushes (gm msg_2700b654: one batch, one push, no hand-posting): the backfill plans all its voice questions
in one sweep, so they go out as ONE questionnaire ("8 calls need you to pick your voice"), with one question
per call, oldest first. Acceptance test: 8 calls back-filled, exactly one questionnaire, one push. Then I tell
gm the batch is out, with the call titles.

## Files and owners
- New: `scripts/postcall/voices.py` (resolve, binding and near-name checks, quote picking, card text).
- Changed: `extract.py` (ground takes the voice set, ambiguous quotes, binding guard on elimination),
  `participants.py` (takes the voice set), `extractor.py` (hint), `ledger.py` (voice_requests,
  error_kind, the apply transaction, alarm_date), `effects.py` (voice send/lookup with a JSON-array
  `--options`, write-in read), `pipeline.py` (voice planning on failed_final, apply_voice_answers, the
  eligibility check), `sweep.py` (step order, alarm).
- All owned by postcall-dev. No change to approval.py (its JSON-array `--options` already exists), the
  dashboard or API routes.
- Tests under `scripts/postcall/tests/`, RED first, notify fenced (APPROVAL_DB_PATH scratch,
  NTFY_TOKEN_FILE at a missing path, asserted first). Fixtures use the label patterns above with no real
  names.
- One test per codex r1 finding:
  - a wrong-name attendee is not eliminated;
  - the split voice is honoured by participants;
  - a stale answer is not applied;
  - a replay applies once;
  - trust is unchanged;
  - quiet hours hold the card;
  - an option with a comma keeps its numbering;
  - the alarm covers failed effects and unresolved write-ins.

## Changes from v1 (codex r1, SPEC-BLOCK)
1. A verified person is not a verified voice: elimination now needs an in-recording binding (a
   self-intro or being addressed by name), not a contact or attendee match.
2. One authoritative voice set in `voices.resolve`, used by ground, participants and trust. The override
   supersedes the named-label inference. Quote-to-speaker checks are kept, and conflicts are counted.
3. Answers are bound to the content hash and the shown option mapping. A stale answer gets a new request
   and the old card is closed.
4. Recovery contract: scope limited to first-ingest failures (all 8 are). One transaction applies the
   override, the reset and the rack. Revision stays 0.
5. No `confirmed` trust value. Trust stays as for any proven call.
6. A dedicated `voice` effect with op_key lookup and the quiet-hours gate. Answers are applied in their
   own step before processing, in both modes, with write-in read.
7. Options go as a JSON array with a stored mapping. No quote text goes in an option.
8. `error_kind` column and candidate count persisted.
9. The alarm also covers failed effects, unresolved write-ins and recovered-then-failed calls. Daily
   dedupe is via the `meta` key.
10. Labels are numbered, overflow and one-turn labels are handled, share of words is a character count,
    ambiguous quotes are dropped and counted, and the backlog is batched into one push with an
    acceptance test.

## Changes from v2 (codex r2, SPEC-BLOCK; 6 of 10 r1 findings RESOLVED)
- r1 #1: being addressed by name no longer binds a label; only a self-intro in that label's own turn does.
- r1 #8: a backfill re-extracts the 8 calls once to get the real error kind and candidate count.
- r1 #9: the alarm covers answered-but-unapplied requests (still `sent` after 15 min, or with `last_error`).
- r1 #10: ambiguity detection uses `locate_quote`'s own normalisation (`locate_all`); a recovered call that ends empty becomes `applied_empty` and is alarmed; write-ins can name labels that were not shown; quiet hours stay on the ledger gate (the notify layer has none configured); backlog push batching is a decision for gm.
- New: a stale answer plans a replacement only if the call is still eligible; a call that succeeds closes its open request as `obsolete`.
- New: there is a separate `voice_answer()` adapter method, and `request_answer` is unchanged.
- New: there is no `process()` eligibility exception. Re-entry is only via the atomic reset, and the retry ceiling applies after it.

## Changes from v3 (codex r3, SPEC-BLOCK: 9 of 10 r2 findings RESOLVED; gm msg_2700b654, msg_b0101bac, msg_09161c73)
- r3 new-1: a send-time check re-tests each call (still failed_final/attribution, same hash, no effects) and leaves out obsolete ones. An all-obsolete batch is marked obsolete in the ledger and never sent. After the send, an all-obsolete questionnaire is retired.
- r3 NEW: overrides are keyed by (call_id, content_hash), extractor hint included. An old override never authorizes labels in a new transcript. A red test covers it.
- gm: one push for a batch. Voice questions go out as one questionnaire per sweep (one menu question per call, free-text write-in), not one menu card per call. The ledger quiet gate covers `voiceq`.
- gm/Shaw: Pocket speaker names are untrusted. A named label is shown neutrally ("Pocket labelled this ...") in normal order, never as the likely one. The "Sean" pattern (a person talked about, never on the call) is in the fixtures.
- Clips: quotes only, per gm.
- Codex round cap (3) reached on the spec. The build gets its own codex review, with these r3 points as the bar.
