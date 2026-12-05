# RFC 0002 — "While you were away": anchor on your last real action

**Status:** proposed, for agreement on the shape before any code
**Author:** orchestraos-builder (gen 33)
**Decision owner:** the operator (answered "Spec it first" on card `apr_8abf5935`), with gm
**Builds:** server half in this repo (orchestraos-builder); iOS card (ios-watch-dev); web card (webos-dev)

---

## 1. The ask

> Rebuild the "While you were away" card around your last real action (which device, what you said,
> what came of it), with a tap-to-expand summary of what moved since.

## 2. Why today's card misses

The card reads `GET /briefing` (`scripts/watch_gateway.py`, `handle_briefing`):

| Line on the card | Where it comes from | What is wrong |
|---|---|---|
| pending / answered counts | `ApprovalStore.pending_to_notify()`, `history(50)` | Repeats the approvals page. Nothing ties it to when you left. |
| "crashed" | every agent in the fleet cache with state `crashed` or `stopped` | Counts long-retired seats and service panes. It is not "what broke while you were gone". |
| "last spoke by voice" | `GET /voice-memory` -> `<data>/state/voice-memory.json` | **Wrong path.** Arturo writes `<data>/state/arturo/voice-memory.json` (`ARTURO_STATE`, `services/arturo/arturo-proxy.py`). The gateway reads the old un-namespaced file, which nothing writes any more. Measured on a live install: gateway file last written 2026-08-23, Arturo's file written today. |
| `since=` | a timestamp the client picks | The server has no idea what "away" means, so every client guesses. |

## 3. What already exists (this is mostly assembly)

| Your action | Recorded today | Device on the record? |
|---|---|---|
| Answered a card | `approval_requests.answered_at`, `answer_surface` (web, phone, watch, ...), `answer_device` (`<device_id>:<label>`) | **Yes** (for device tokens; NULL for the legacy fleet token) |
| A voice call | one journal per call under the voice-calls dir (`services/arturo/call_journal.py`): `started_at`, `ended_at`, `turns[]` (your words with `role: user`), `summary`, `page` (the calling channel), `origin` | **Channel only.** No device id. See §7 Q1. |
| A chat message to an agent | `messages` rows with `from_agent = 'operator'` (`/api/chat-history?view=operator`) | **No.** See §7 Q2. |
| Opened a screen | `device_tokens.last_seen` is touched on **every** authenticated call, background polling included | **Not usable as is.** It cannot tell "looked at the app" from "the app polled". See §5.3. |

## 4. The card

**Collapsed (one line).** It names the anchor and a count, with no number another page already shows:

> Since your call from **Quest** at **2:04 pm**: **7 things moved.**

**Tapped (expanded):**

1. **You asked:** "<your words, trimmed to ~140 chars>", to **<agent>**.
   **Outcome:** done / still working / waiting on you, with a link to the agent or the card.
2. **Everything else** (3 to 6 bullets, newest first, each linking to its page):
   - new cards waiting on you;
   - tasks an agent marked done;
   - real crashes: a seat that is in the registry, not retired, and went `crashed` **after** the anchor;
   - an agent message addressed to you.

   Never a rotation or any other lineage event (a seat's new generation, a swap, a promotion): an agent's chat is one
   continuous conversation to you, so the card never lists one or names one in its summary (2026-12-02).
3. A one-paragraph **summary**, written once per anchor and cached, so the card opens instantly (§5.4).

**Anchor toggle:** "since my last action" (default) or "since I last opened any screen" (§5.3).

Nothing on the card is a count of a whole table. If nothing moved, it says so: "Nothing moved since your call at 2:04 pm."

## 5. Server: one new endpoint

### 5.1 `GET /away?anchor=action|screen`

Read scope, the same as `/briefing`. Response:

```json
{
  "ok": true,
  "anchor": {
    "id": "a_<sha256 of kind+ref, 12 hex>",
    "kind": "call | answer | message | screen",
    "at": "2026-10-10T14:04:11Z",
    "device": "iPad",
    "device_source": "label | channel | answer_device | none",
    "surface": "voice | phone | watch | web | unknown",
    "said": "make the away card start from my last action",
    "target": "gm",
    "outcome": {"state": "done | working | waiting_on_you | unknown",
                "link": "/agents/gm", "card_id": null,
                "answer": "first line of the answer (done only)", "answered_at": "..."}
  },
  "moved": [
    {"kind": "card | task_done | crash | message",
     "at": "...", "text": "...", "link": "...", "agent": "..."}
  ],
  "moved_count": 7,
  "down_now": [{"kind": "crash", "agent": "...", "text": "... is down", "link": "..."}],
  "summary": {"text": "...", "anchor_id": "a_...", "generated_at": "...", "source": "brain | rules"}
}
```

### 5.2 Picking the anchor (`anchor=action`)

The newest of the following:

- the newest answered card with `answered_by = 'operator'` (`answered_at`, `answer_surface`, `answer_device`);
- the newest voice-call journal with at least one `user` turn (`ended_at` or else `started_at`; `said` = the first substantive user turn);
- the newest `messages` row with `from_agent = 'operator'` (`said` = its body).

No anchor at all (a fresh install): `anchor: null`, and the card falls back to "Welcome back" with the moved list since the install started.

**Outcome rule** (deterministic, no brain):

- a card answered by you: `done` once the requesting agent has resumed (its state left `waiting` after `answered_at`), else `working`;
- a chat message to an agent: `waiting_on_you` if that agent has a pending card created after the anchor; else `working` if it is working now; else `done` if it went idle after the anchor; else `unknown`.
- a voice call: taken from its call journal, never inferred (gm msg_8a661e3c): `working` while the journal is live, `done` once it ended, `unknown` otherwise, plus the journal's own summary (secret-scanned). New cards after the call still appear under `moved`.

### 5.3 "Since I last opened any screen" (`anchor=screen`)

`last_seen` cannot answer this (§3). New, small: **`POST /presence {"foreground": true}`**, sent by a client when its app or tab comes to the foreground. The server stores `foreground_at` per device. `anchor=screen` uses the newest `foreground_at` across your devices. Writes are debounced per device (60 s), because clients send on every foreground. It also reads `/surface` (`state/arturo/active-surface.json`), which shipped builds already send on every screen change: a device whose route is non-null was on screen at its `updated_at` (a null route means backgrounded and is ignored). That makes `anchor=screen` useful before any build sends `/presence` (gm msg_71cd9caa, condition 4). Only the newest time is used, so `/surface`'s own write rate needs no debounce here. With neither signal, `anchor=screen` returns `anchor: null` with `reason: "no_presence_yet"`. It never falls back to `last_seen`.

`POST /presence {"foreground": true}` never touches the viewing focus that park-idle reads (a body without `viewing` used to clear it). Without a device token the client must send its own `client_id` (the web dashboard: surface + client_id is the key).

### 5.4 The summary

- It is written once per `anchor.id` and cached at `<data>/state/away-summary/<anchor_id>.json`. The cache is invalidated only when `moved_count` changes.
- **Brain path:** a short prompt over the `moved` list and the anchor. Same provider seam as the rest of the product, so it is not Claude-only. Target under 80 words.
- **Rules path** (no brain configured, or the call failed): the first three `moved` items joined as a sentence. `source` says which one ran, so a client can show it honestly.
- Cost: at most one brain call per new anchor, so a handful a day.

### 5.4a Only after a while without input (2026-12-02)

The operator's rule: the card appears only after a certain time with no input from them. Every answer carries
`away_for_s`, the seconds since the operator's last input anywhere, and `show`. Input is counted only on positive
evidence that a person made it: a message they sent any agent (the whole ledger and its rotated file; never an
automated send), an answer on any card, a voice call (now, while it is live), a live terminal they attached (now,
while it is open), or an answer to a live menu that carries a device or came from the web (a bare fleet-bearer
answer, which an agent can make, never counts; a web answer counts only when it names who answered).
A call journal left live longer than 4 hours counts from its start. `away_for_s` is `null` when there has been no
input yet.
`show` is true when `away_for_s >= min_away_s`, or when there has been no input yet. Every answer carries `min_away_s` itself,
so an app can decide on foreground whether to ask at all. `min_away_s` comes from
`orchestra.toml` `[away] min_away_s`: whole seconds, default 1800, re-read when the file changes. With `show`
false the answer keeps its anchor and `moved_count` but sends `moved: []`, `summary: null`, `down_now: []` and
`cards: []`, and the client draws nothing.

### 5.4b Since you last looked (2026-12-02)

The operator's second rule: the card says what happened since they last LOOKED, not since their last message.
The client keeps its own last-presence time (the last mouse move, scroll, key, click or visible tab, or the app
coming to the foreground) and sends it: the web calls `GET /api/away?agent=<id>&since=<iso>`, and the apps call the
gateway's `GET /away?agent=<id>&since=<iso>` directly. Both get the same body, because the gateway builds the whole
card (`scripts/away.py` `build`) and `/api/away` only forwards to it. A missing `since` falls back to the anchor
(the last message), a `since` later than now is ignored, and a malformed one, or one without a zone (`Z` or an
offset), gets a 400.

- `moved` is counted from `since`. Its summary is the rules sentence, never cached nor handed to the brain (a
  `since` moves with every look).
- `cards[] {id, title, state: waiting|answered, at}` lists cards filed for the operator that still wait and cards
  they answered in that window, up to 10, newest first. A dismissed card is not an answer. Lineage cards never
  appear.
- `replies[] {ts, one_line}`, on one agent's card only, lists every reply that agent's chat drew for the operator
  since then, newest first, up to 20. Each line is at most 140 characters. The gateway reads them from the API's
  `GET /api/agents/<id>/replies?since=<iso>`, which uses the chat's own reading of the conversation (stitched across
  generations, only what the chat shows the operator, wake replies dropped) and passes every reply through the
  secret redactor. `replies_count` gives the total, `replies_answers` the turns they came in, and `replies_partial` is true when the
  read window ended before `since` or the replies could not be read (2 s timeout).
- `deliverables[] {title, url}` are the links in those replies, up to 10.
- `in_short` is one line counting answers (turns, not lines), cards waiting, cards answered, links and other items. "Nothing moved
  since then." is said only when all of these are empty. When the replies could not be read, it says so instead.
  A rules summary that says "Nothing moved" while anything landed is replaced by `in_short`.
  When the window starts at the operator's last look (`since`), the empty line is "Nothing new since you last looked."
- The anchor's `outcome` on one agent's card comes from what the chat answered after the action, not from the
  seat's pane state when the operator looks (2026-12-03: a seat busy with later work read "still working" on a
  question it had answered). Any reply after the action that is not an acknowledgement (its last line is the ack
  marker `⤷ continuing`) makes it `done`, with `answer` (that reply's first line) and `answered_at`. Ack-only
  replies (a progress reply ends on the marker too; an answer never does) make it `working`, whatever the pane says,
  with `progress`: the latest such reply's first line. Only replies after the action count, even when the look
  came before it. A card the seat filed that still waits keeps `waiting_on_you`. The replies are read from
  the action even when the operator looked later, and they are the root's stitched chat, so an answer from a later
  generation counts.

While `show` is false these lists are empty, `in_short` is null, no chat is read and nothing is written.

### 5.5 `/briefing` and `/voice-memory` stay

Shipped apps read it. It keeps its shape and gets two honesty fixes in the same PR:

- "crashed" = registry seats that are not retired and are crashed, not every pane in a stopped state;
- `/voice-memory` reads Arturo's file (`state/arturo/voice-memory.json`), falling back to the old path only when the new one is absent; "last spoke by voice" can then also be checked against the newest call journal.

It is marked deprecated in its docstring, in favour of `/away`.

## 6. Tests (server, written first)

- Device naming: `X-Device-Label` wins; without it the card gets the channel only (`device: null`, `surface: "phone"` rendered as "on iOS"), never a guess.
- Anchor selection: each source wins when it is newest; ties break deterministically; the legacy fleet token's answers show `device: null`, not a guess.
- Outcome rule: each of the four states from a fixture, plus `unknown` when the agent is gone.
- `moved` holds only DATED events strictly after the anchor: pending cards for you, tasks done, messages to you; never a rotation or an item that only reports one. Seat status is not an event: it goes to `down_now`, which lists registered agent seats that are down now and never an unregistered pane, a service seat (runtime "service"), a seat whose registry status is retired, parked or archived, or a long-dead relic. An answer counts as yours only when stamped `answered_by = 'operator'` (agent-authored gates and unstamped older rows do not).
- `anchor=screen` with no presence returns `null` and never uses `last_seen`.
- The summary is cached per anchor, regenerated when `moved_count` changes, and falls back to rules with `source: "rules"` when the brain raises.
- `/briefing`: a retired crashed seat is not counted. `/voice-memory` serves Arturo's file when both exist, and the old one only when Arturo's is absent.

## 7. Open questions (for gm and the app owners)

1. **Device on voice calls. ANSWERED (ios-watch-dev):** the channel is not enough, and today it is silently wrong. The iOS app sends `X-Surface: phone` from one literal (`RelayVoiceEngine.swift:68`), and the same binary runs on the iPhone and the iPad, so an iPad call is journaled as "phone". **Agreed:** `X-Surface` stays as is (phone | watch). Builds from 282 on add `X-Device-Label` (`iPhone` / `iPad` / `Apple Watch`, derived on the device), and the server stamps it on the journal at call start. **Absent-tolerant:** every shipped build today lacks the header, and the iPad updates rarely. Without the label the card states only the channel's truth ("on iOS", "on the watch"), never a guessed device. A card that names the wrong device is worse than one that names none.
2. **Device on chat messages.** Operator messages carry no device. Proposal: stamp `"<device_id>:<label>"` on operator messages sent through the gateway, the same way `answer_device` is stamped on answers. One new column, read-only for everything else.
3. **Presence signal. ANSWERED for iOS (ios-watch-dev):** yes. One call from RootView's existing `scenePhase == .active` handler covers the iPhone and the iPad. Sizing: `.active` fires on every foreground, including glances and app-switcher passes, so **the server debounces** (one stored `foreground_at` update per device per 60 s; the newest value wins). No signal while the app is not running, so a gap means "not foregrounded", never "absent". The watch has its own lifecycle and is **not** covered by this yes, so watch presence is still open. Web (webos-dev) is still open.
4. **Where the card lives.** The Arturo tab only (today), or also the dashboard home?

## 8. Order of work

1. Agree on this shape (gm, ios-watch-dev, webos-dev).
2. Server PR in this repo, test-first (not gated on the client half; the iOS build that sends the label and presence comes with 282): `/away`, the `/briefing` honesty fixes, `/presence`, and the message device stamp if Q2 is yes.
3. Clients render `/away` (iOS: `ArturoView.swift`; web).
4. Live: orchestra-builder applies the reviewed server diff.
