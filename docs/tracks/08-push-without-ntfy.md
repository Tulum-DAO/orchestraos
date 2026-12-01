# Track 8 — Push without ntfy

Size: S/M · Labels: `track`, `notify`, `ios`

## Problem

Push notifications for approval cards go through ntfy today:
`scripts/approval_notify.py`'s `_default_ntfy_publish()` (~line 395) posts to
`NTFY_BASE` with a bearer token from `~/.config/jarvis/ntfy-token`, and refuses
outright if that token is missing ("ntfy token missing ... refusing to push
unauthenticated"). That means push requires standing up and trusting a third
server (self-hosted or otherwise) even for a single-operator install with the app
already paired directly to the gateway.

The push is also one-way in practice. The process that consumes its action-button
taps (`scripts/approval_listener.py`) is not in the supervisor's process table and
is not running on the operator's reference fleet, so no card has ever been answered
through ntfy: of 628 recorded decisions the answer surfaces were watch 152, agent
CLI 37, phone app 15, web 2 — ntfy zero. Two consequences for this track: `none` is
the intended default for a single-operator install (the card is durable in the
ledger the instant it is filed, and the app polls), and an APNs push must deep-link
into the app rather than inherit ntfy's dead-end button pattern.

## Decided (2026-10-08): the token route

The registration route below changed shape after the iOS and watch builders reviewed it.
What is built:

- `PUT /push/token {token, platform: iphone|ipad|watch|mac, bundle_id, env: sandbox|production, rev}`
  and `DELETE /push/token {token, rev}`, in `scripts/watch_gateway.py`, stored by
  `scripts/push_tokens.py` in `<data dir>/state/push-tokens.json` (0600).
- **Bound to the caller's bearer, not a device id in the path.** The shared fleet bearer has
  no device id, and a caller-bound route can't touch another device's tokens.
- **No defaults.** `platform` tells devices apart under a shared bearer; `bundle_id` is the
  APNs topic (the watch app has its own) and must be on an allowlist
  (`ORCHESTRA_PUSH_BUNDLE_IDS`, default the published app's two); `env` picks the APNs host
  (TestFlight and App Store builds register production tokens, Xcode builds sandbox ones).
  **If you build the app yourself** under your own bundle ids, set
  `ORCHESTRA_PUSH_BUNDLE_IDS=<your app id>,<your watch app id>` on the gateway, or every
  registration is refused; and send with your own APNs key (`ORCHESTRA_PUSH_DELIVERY=direct`).
- **`rev` orders everything; the client must grow it on EVERY PUT and DELETE**: send
  `max(last_rev + 1, now_ms)`, so a clock set backwards still moves forward.
  An APNs token belongs to the app install, not the pairing, so Forget-then-pair-again keeps
  the same token. A PUT at or below the stored rev changes nothing (`registered: false`, with
  `reason: "stale_rev"`); a DELETE below it changes nothing (`removed: false`); a DELETE is
  remembered for 30 days (`reason: "forgotten"`), so a delayed older PUT can't bring a
  forgotten device back. A rev more than a day ahead of the gateway's clock is refused, so no
  request can pin a token for good.
- **A token belongs to its owner.** Another device can take it over only when the owner is
  revoked, or when the owner is the shared fleet bearer (a phone moving onto its own token),
  and only with a strictly newer rev. Otherwise the PUT gets `reason: "owned"`.
  - Moving a device off the shared fleet bearer onto its own token is never stuck: a token the
    fleet bearer holds is taken over by the next PUT with a newer rev.
  - Re-minting a device's token is never stuck either: `/device/upgrade` revokes the previous
    token for that label, so the old owner is dead and the takeover succeeds. A duplicate minted
    by hand stays `owned` until the old device is revoked with `orchestra devices`.
  - Good hygiene, not a requirement: Forget the token with the old bearer before discarding it.
- **Tokens die with their owner, on positive evidence only.** A sender reads `push_targets()`:
  it sends only to owners it can confirm are alive, prunes owners it can confirm are dead, and
  skips without pruning any owner it can't read. Dead means a revoked device, or a fleet
  bearer that `orchestra rotate-fleet-token` recorded as retired (fleet tokens are filed under
  a fingerprint of the bearer). A sender that merely reads a different bearer (another HOME or
  token file) does not count that as a rotation. Missing data never deletes a token.
- **Bounded:** 8 tokens per device, 16 for the fleet bearer (phone, iPad and watch in two
  envs), and 32 remembered Forgets per principal; the oldest is evicted. Tokens are stored lowercase. A corrupt store file is moved
  aside, never overwritten.
- `GET /gateway/capabilities` lists `"push"` in `features` whenever the route exists, and
  `push: {delivery: "direct"|"relay"|"none", bundle_ids}`; delivery comes from
  `ORCHESTRA_PUSH_DELIVERY`, else `[push] delivery` in `orchestra.toml`, and is `"none"` unless set. The app registers only when delivery
  isn't `none`, and keeps polling regardless.

## Built (2026-11-28): the direct sender

- `scripts/apns_sender.py`: token auth (an ES256 provider token from the `.p8`, reused 50 minutes,
  renewed once on `403 ExpiredProviderToken`), HTTP/2 to each token's own host (its `env`) under its
  own topic (its `bundle_id`). `410 Unregistered` removes the token; every other refusal keeps it.
  Results and logs name a token by fingerprint only.
- Config by reference, `[push]` in `orchestra.toml` (`delivery`, `key_path`, `key_id`, `team_id`,
  `bundle_ids`), each overridden by its env var. Nothing is defaulted; a key file readable by others
  is refused (`key_mode`).
- The payload: `aps.alert {title: agent, body: question}`, `aps.category` = `decision` |
  `questionnaire` | `human_task`, `thread-id` = agent, `apns-collapse-id` = card id, plus `card_id`,
  `kind` and `deep_link` (`orchestra://card/<id>`). No answer URL or credential: the app answers in
  the app.
- Every registered device is alerted: each phone, iPad, Mac and watch token, on its own topic. (A
  phone's alert reaches a worn watch only while the phone is locked, so the watch gets its own.)
  Platform `mac` is accepted.
- Bursts: three alerts a minute, then ONE summary push ("N more cards are waiting",
  collapse id `orchestra-burst`, a sound only the first time) until the minute moves on.
- The gateway holds the sender (one provider token, one connection, one burst count):
  `POST /push/send {card_id} | {qnr_id}` (scope `message`) pushes a PENDING card, its words taken from
  the ledger. `approval_notify.notify()` / `notify_questionnaire()` call it when delivery is `direct`
  and stamp the card notified only when something was sent; otherwise (no device registered, the
  gateway down or refusing) today's ntfy path runs unchanged. Claimed in the outward ledger as
  `notify.apns`.

Still to build: done/failed pushes (no event source yet), and the relay for App Store installs,
which can't hold the app owner's APNs key.

## Design

A `notify` backend abstraction for push specifically (distinct from the channel
plugins in Track 6, which are for chat-style notify — approval-card *push* is its
own concern): `apns`, `ntfy` (today's path, unchanged), and `none` (in-app polling
only — the app already has to poll for state anyway; `none` just means "don't also
push").

`apns` needs: a bundled Apple Push key (`.p8`) referenced from `orchestra.toml` by
path (never embedded in the file), the app's bundle id and team id (already in the
iOS app's config per the extraction notes — `Config/Base.xcconfig`), and device
tokens sourced from Track 1's pairing (`paired_devices` gains a `push_token`
column, set when the app registers for remote notifications and reports its token
back to the gateway via a new `POST /pair/devices/<id>/push-token` route — the app
already has a `/register-device` gateway call in `GatewayClient` per
`docs/GATEWAY_API.md`'s endpoint list; build the token round-trip on that existing
call shape rather than inventing a new client-side pattern). When a
card is created, the same code path that calls `_default_ntfy_publish` today calls
whichever backend `[notify] push_backend` selects, looked up per paired device (a
device with no push token registered just doesn't get a push — no error).

## Files you will touch

- `scripts/approval_notify.py` — generalize the push call site around
  `_default_ntfy_publish` (~line 395) into a backend-selectable function; keep the
  ntfy path byte-for-byte identical when selected.
- `scripts/watch_gateway.py` — new `POST /pair/devices/<id>/push-token` route
  (depends on Track 1's `paired_devices` table existing); add the `push_token`
  column. The `<id>` here is the `device_id` Track 1's `/pair/claim` now returns
  and the app keeps in Keychain — without that field in the claim response the
  app has no way to learn which row is its own.
- `scripts/notify_apns.py` (new) — APNs HTTP/2 provider-API client (token-based
  auth via the `.p8` key, not the older certificate-based auth); keep it small and
  dependency-light, matching the rest of `scripts/`'s style (plain `requests`/http
  calls, no heavy push SDK).
- `orchestra.example.toml` — `[notify] push_backend = "apns" | "ntfy" | "none"`,
  `[notify.apns] key_path`, `team_id`, `bundle_id`, `key_id`.
- `orchestra_cli/doctor.py` — a `notify:push` row reporting the active backend and
  whether its required config/credentials are present.
- iOS repo — register for remote notifications, report the device token to the new
  gateway route, handle a received push (deep-link to the card).

## Steps

1. `grep -n "_default_ntfy_publish\|ntfy_token" scripts/approval_notify.py` —
   confirm today's single call site before generalizing it.
2. Build `notify_apns.py` against Apple's provider API in isolation first (a
   standalone script that sends one test push to a known device token) — prove it
   works before wiring it into the approval flow.
3. Add the `push_token` column and the pairing-time registration route; confirm a
   paired device's token round-trips (`GET /pair/devices` shows it).
4. Wire `approval_notify.py`'s push call through the backend selector; with
   `push_backend = "apns"` and no ntfy token configured anywhere, create a card and
   confirm a push arrives on a paired device.
5. Confirm `push_backend = "none"` sends nothing and the app still sees the card
   via its normal poll.
6. `orchestra doctor` with each backend selected — confirm the `notify:push` row
   matches reality (OK when configured, a clear remedy when not).

## Acceptance test

An approval card raises an APNs push notification on a paired device (Track 1) with
no ntfy server configured anywhere (`NTFY_BASE` unset, no ntfy token file). The
push deep-links to the card in the app.

## Start prompt

```
I'm working Track 8 (push without ntfy) for the OrchestraOS hackathon.
This depends on Track 1 (device pairing) for the device-token registration
path — check whether paired_devices exists in scripts/watch_gateway.py
before starting; if not, coordinate with whoever has Track 1 or build a
minimal stand-in table and note the merge conflict for later.
Read docs/tracks/08-push-without-ntfy.md in this repo for the full design.
Files to touch: scripts/approval_notify.py (generalize the push call site),
scripts/notify_apns.py (new APNs client), scripts/watch_gateway.py (new
push-token registration route), orchestra_cli/doctor.py (notify:push row).
Start by proving the APNs client works standalone against one known device
token (Step 2) before wiring it into the approval flow — isolate vendor
integration risk from the harness plumbing.
```

## Out of scope

- Android push (no Android app in this repo yet).
- Rich push actions (approve/deny directly from the notification) — v1 deep-links
  into the app, it does not act from the lock screen.
- Multi-provider push fan-out to more than one paired device per card (send to all
  paired devices with a registered token; no per-device routing rules yet).
