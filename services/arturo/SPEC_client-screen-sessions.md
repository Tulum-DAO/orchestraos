# SPEC: client screen sessions (ARTURO-V3 P1.1 slice S2)

This is the interface contract for the session-bound screen. The server rules live in
`services/arturo/client_screen.py` and are pinned by `services/arturo/test_client_screen_s2.py`. The gateway
`/surface` store, the web dashboard and the iOS app are built against this document. Change the module, its tests
and this file together.

## 1. Goal
Arturo answers "what am I looking at?" from the screen of **the client that asked**: the tab that sent the typed
turn, or the app that opened the voice call. It never uses another client's page, an install-wide "current screen"
or the most recent post from any device. When the right screen is not known, Arturo says the screen is unavailable.

## 2. Sessions (server-issued)
- Each app instance or browser tab asks the gateway for its own `client_session_id` once, when it starts. A reload
  or a new tab gets a new one; web keeps it in `sessionStorage`, not in `localStorage`.
  - `POST /surface/session` with body `{"device": "web" | "ios" | "watch"}` and the gateway's normal auth.
  - The answer is `{"ok": true, "client_session_id": "<opaque, at least 16 chars>"}`.
- The principal comes from the request's auth, never from the body. A session belongs to the principal that opened
  it, and no other principal can post to it, read it or bind a call to it.
- A session the server no longer knows (after a gateway restart, or an evicted idle tab) refuses with
  `unknown_session`. The client then opens a new session and posts again from revision 1.

## 3. Observations (client -> server)
`POST /surface` with:

| field | type | rule |
|---|---|---|
| `client_session_id` | string | the one issued in section 2 |
| `revision` | int >= 1 | strictly increasing per session; each post, heartbeat included, takes the next number |
| `route` | string | starts with `/`, at most 200 chars, query string dropped |
| `entity` | `{kind, id}` or null | kind is `agent`, `approval` or `project`; id matches `[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}` |
| `overlay` | `{kind, id}` or null | the top layer when one covers the route (for example the GM overlay: `{"kind":"agent","id":"gm"}`) |
| `selection` | `{kind, id}` or null | the card or row the user selected (kind is a lower-case word) |
| `captured_at` | finite number (epoch s) | when the client rendered this view. It is informational only and never used for expiry |
| `sharing` | bool | false when the user turned screen context off |
| `foreground` | bool | false when the app or tab is hidden |

The gateway answers `{"ok": true, "client_session_id", "revision", "received_at"}`, where `received_at` is the
server's clock. A refusal is `{"ok": false, "refused": "<code>"}`:
- `reordered`: the revision is not newer than the last acknowledged one. The newer record stays.
- `invalid`: a field breaks the table above. Nothing changes.
- `unauthorized`: the session belongs to another principal.
- `unknown_session`: see section 2.

Dismissal ("screen off for this message"): a typed turn sends `context: {"dismissed": true}`, with or without its
route. The server then drops everything screen-derived for that turn together: the context line, the cards on screen,
the host app's page data and its finance snapshot (never fetched). `read_screen_context` answers with the `dismissed`
refusal. This is the P1.1 S1 rule (#1102). Privacy markers in the context still apply.

When to post:
- On every change of route, entity, overlay or selection.
- At least every 60 s while the client is foreground and sharing, as a heartbeat. A record expires
  `RECORD_TTL_S` = 120 s after the server receives it.
- Once with `foreground: false` when the app or tab is hidden, and once with `sharing: false` when the user turns
  screen context off.

A post with no `client_session_id` (the legacy `{device, route, hint}` or `{device, stack}` shapes) keeps working for
older builds. It never feeds a session and can never answer a typed turn or a call's screen read.

## 4. Voice calls
- A call is opened with the `client_session_id` of the client that places it: as a query parameter on the native
  socket, or in the relay's call start. The server binds a `voice_session_id` to that client session.
- Binding a call to a session of another principal is refused (`Unauthorized`). Binding to an unknown session is
  refused too (`UnknownSession`).
- During the call, the call's screen is that one client's latest acknowledged record. Posts from other tabs or
  devices never reach it, in any order. After the call closes, reads refuse with `closed`.

## 5. Reads (server side)
`lookup(client_session_id, principal, revision=None)` and `lookup_voice(voice_session_id, principal, revision=None)`
return `(record, None)` or `(None, code)`. The checks run in this order:
1. `invalid` when a pinned revision is not a positive integer (a bool, float or string is refused). This is checked
   before anything else, so it wins even for an unknown session or another principal; it is still fail-closed.
2. `unknown_session`
3. `unauthorized`
4. `closed` (calls only)
5. `missing` (nothing posted yet)
6. `unacknowledged` for a revision the server never acknowledged, gaps included (revisions only have to increase).
   `expired` is for one that was acknowledged but has dropped out of the kept history (`HISTORY` = 32). The server
   keeps the last `ACK_EVIDENCE` = 4096 acknowledged numbers per session; anything older than that reads as `expired`,
   because it can no longer be told apart.
7. `expired` (server receive time + `RECORD_TTL_S` has passed)
8. `backgrounded`
9. `sharing_off`

`refusal(code)` is what the caller hears. It always says the screen is unavailable. A read returns a copy: changing
it changes nothing in the store.

## 6. One wire shape
`serialize(record, path)`, with `path` set to `relay` or `native`, returns exactly these fields on both paths:
`client_session_id, principal, device, revision, route, entity, overlay, selection, captured_at, received_at,
expires_at, sharing, foreground`.

## 7. Utterances, subject and modes (S3)
- **Utterance binding (server-issued ids):** when the caller speaks, the server calls
  `open_utterance(voice_session_id, principal)`. It issues the call's next utterance id (a monotonic sequence) and binds
  it to the revision acknowledged at that moment, or to the refusal at that moment. A page posted later never answers
  for it. Clients and paths echo the id they were given; they never mint one. `bind_utterance(..., id)` is the
  echo/retry path: it returns the first binding (a refusal included) and never binds anew.
  Ids are server-issued because a retry of an old event must never look like a new utterance. The call keeps a
  rejection floor, the highest id it has issued. The call keeps `MAX_UTTERANCES` = 256 bindings. An id at or below the
  floor that is no longer kept reads as `evicted` and re-binds as `replayed`, however long the call runs. An id above
  the floor was never issued (`unacknowledged`). A non-integer id is `invalid`.
- **Reference:** `reference(..., id)` reads the bound revision and sets `changed_since` when the client's latest page
  points somewhere else (route, entity, overlay or selection). A heartbeat with the same page is not a change. On
  `changed_since` Arturo asks which one was meant instead of guessing.
- **A fresh "what am I looking at":** reads `lookup_voice`, the call's latest acknowledged revision only.
- **Screen and subject are separate:** `focus()` returns `{mode, screen, discussion}`. `screen` is the overlay, else
  the entity, of the latest readable page. `discussion` is set only by `pin(entity)` (a typed `{kind, id}`).
  Navigation never sets it, so browsing alone never changes the subject or authorizes an action.
- **Modes:** `follow` (the default; `set_mode("follow")` also clears a pin), `pinned` (entered by `pin`, left by
  `clear`), and `disabled`. In `disabled`, every screen read (`lookup_voice`, `reference`, `focus().screen`) refuses
  with `disabled`, and a pin stays the subject. Only the call's principal can change modes or pins.
- The client shows the screen chip and the pinned subject separately, with clear and discuss controls backed by these
  calls. The gateway routes for them come with the wiring.

## 8. Not in S2/S3
- **Authorization of typed entity ids:** waits for the P0.1 principal design.
- **Wiring:** the gateway endpoint and the client changes are built by their owners on this contract. Native and relay
  wiring follow once the gateway store exists. iOS stays mockup-only until device acceptance.
