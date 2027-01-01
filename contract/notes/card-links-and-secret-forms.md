# Card links, secure-form links and code kinds

Status: server and contract (scripts + gateway + API feeds). The dashboard, iOS and watch draw it.

## Why

A secure form showed a 700-character Google sign-in URL as plain text in its summary: the operator could neither tap
nor copy it. A one-time-code field opened a number pad for an alphanumeric Google code. The operator's words: "Make
sure these secure forms allow for clickable links and copy-able text" and "give me a button when I need to connect
to something".

## The link object

```json
{ "url": "https://accounts.example.com/o/oauth2/v2/auth?client_id=example&state=abc", "label": "Open Google sign-in" }
```

| Key | Type | Rule |
|---|---|---|
| `url` | string | `https://` with a host; `http://` only for `localhost`, `127.0.0.1` or `::1`. At most 4096 characters. No whitespace, control characters or backslash (a browser reads `\` as `/`). A plain-ASCII host: an international name is written in its `xn--` form, so the host a client shows can not use look-alike letters. A bracketed host is an IPv6 address and nothing else. Lengths count characters (code points: an emoji is one). No `user:password@` before the host (refused: it can make one site read as another). |
| `label` | string | The button's words, one line, at most 60 characters, never a URL. `"Open link"` when the author gave none. |

Every value a client receives has both keys as strings and has passed these rules on the server twice: when the card
is written (scripts/card_link.py `validate`) and when it is served (`served`; the API's own reads of the ledger use
api/src/lib/cardLink.ts, the same rules). A stored link that fails them (a hand-written row) is served as absent,
never as a bad link, and never blanks the list. The top-level `link` is the only place a card's link rides out: a
served `evidence` object never carries `link`.

Clients: draw one button with `label` that opens `url` in the system browser (never an in-app web view for a sign-in
page). Long-press / a copy affordance copies `url`. Show the URL's host next to or under the button, so the operator
sees where it goes.

## Where a client finds it

| Card | Path | Served by |
|---|---|---|
| Any approval card (approve/deny, menu, reply card, completion, human task) | top-level **`link`** on the card row: `{url, label}`, or `null` / absent when it has none | gateway `GET /pending-approvals` (absent when none: that list stays byte-identical for the installed apps), `GET /approvals/{id}`, `GET /history`, `GET /attention` (the waiting item's `card`); API `GET /api/approvals/unified` (and history, and `/api/approvals/unified/{id}/card`), `GET /api/agents/{seat}/decisions`, legacy `GET /api/approvals`; `approval.py pending --json` / `history --json` |
| Secure form (`kind: "secret_form"`) | **`menu.secret.link`**: `{url, label}`, absent when the form has none | the same routes (the gateway only to a client that sends `X-Client-Capabilities: secret_form`) |

A secure form's top-level `link` is always `null`: its link is `menu.secret.link`, so a client never draws two
buttons. One rule: `menu.secret.link` on a secure form, top-level `link` on every other card. `menu.link` is not used.

Storage (for server code only): a card keeps it at `evidence.link`; a secure form at `menu.secret.link`.

## `menu.secret.digits`

`menu.secret.digits`: `true | false`. `true` only for kind `otp` (the server serves `false` for a hand-written `true` on any other kind) (a digits-only one-time code: open the number pad);
`false` for `code` and every other kind (open the full keyboard, allow paste). Absent on a form filed before this
change: unknown, so a client falls back to its own rule for the kind. Every secure form filed from now on carries it.

## Secure-form kinds (`menu.secret.kind`)

`password | token | api_key | otp | code | other`

| Kind | Input | After it is stored |
|---|---|---|
| `otp` | digits only, number pad (`digits: true`) | one-time: deleted on its first read (secret_read.py / `secret_store.read`), refused and deleted once 10 minutes old, swept after 10 minutes |
| `code` (new) | alphanumeric, paste-friendly, full keyboard (`digits: false`) | exactly as `otp`: the same 10-minute delete, the same first-read delete, the same read path (secret_read.py) |
| `password`, `token`, `api_key`, `other` | text, masked (`digits: false`) | kept until replaced |

A client that does not know a kind treats it as `other` (masked text, no number pad).

## Authoring

```
approval.py request "Connect Gmail?" --from <seat> --worker-kind pane \
    --link-url "https://accounts.example.com/o/oauth2/v2/auth?..." --link-label "Open Google sign-in"

approval.py human-task --from <seat> --op-key signin-gmail --task "Sign in to Google for the Gmail connector" \
    --link-url "https://accounts.example.com/o/oauth2/v2/auth?..." --link-label "Open Google sign-in"

secret_request.py --from <seat> --name GMAIL_CODE --kind code --label "Paste the Google code" \
    --link-url "https://accounts.example.com/o/oauth2/v2/auth?..." --link-label "Open Google sign-in"
```

`approval.py request`, `complete` and `human-task` take `--link-url` / `--link-label`; the link is stored at
`evidence.link` (merged into a completion brief's evidence, and into a human task's `--evidence`, which must then be
a JSON object) and served as the top-level `link`.

The authoring guard (card_link.guard_text) runs over the text a person reads on a card:

| Command | Text guarded |
|---|---|
| `approval.py request` | the question, `--summary`, `--options` labels, and in `--menu-json` the question, each part's question, each part's `tab_label`, and every option's `label`, `detail`, `description` and `preview` (flat `options` and `parts[].options`) |
| `approval.py complete` | the title (question) and `--summary` |
| `approval.py human-task` | `--task`, `--summary` and the `--blocks` label |
| secure form (`secret_request.py` / `secret_store.request`) | the label and purpose |

A URL longer than 60 characters in that text

- is moved into the link when no link was given (label `"Open link"`, or the words of a markdown `[words](url)`), and
  replaced in the text by `(link below)`;
- is replaced by `(link below)` when it is the same URL as the given link;
- is refused (exit 2, `bad link: ...` naming the flag; secret_request.py `REFUSED: bad_link: ...`) when it is a
  second, different long URL, or a long URL that fails the rules above (an http URL to another host).

A markdown link whose words are themselves a URL (`[https://…](https://…)`) loses the words: the text says `(link
below)`, and a long URL in the words counts as a URL of its own (a second, different one is refused).

Two paths store no link of their own (card_link.guard_fixed), so a long URL there is refused with exit 2 and a
message naming `--link-url` on `request` / `human-task`:

- `approval.py questionnaire`: `--title`, `--summary`, each question's prompt, and each menu option's `label`,
  `detail` and `description`. A questionnaire keeps no evidence, so it has no link button.
- `approval.py repush --title`: the title only changes the card's text. The one long URL it may name is the link
  the card was filed with (its button already opens it): that is replaced by `(link below)`.

So no raw URL longer than 60 characters reaches the text of a card filed by these commands. Shorter URLs stay in the
text as written. Left as written on purpose: a reply card's summary (`--send-payload`) opens with the exact text the
person signs (its question and option texts are still guarded); a completion brief's `--evidence-test` is verbatim
proof and its `--evidence-url` entries are links already. Not guarded yet: `approval.py patch` (`--summary`,
`--block-task`, `--blocks-what`) and `approval.py note --text`, which change a card after it is filed, and cards
written straight to the store by other scripts (menu_bridge.py, headless_cards.py, gate_cards.py,
auth_watch.py).

A secure form asked again with a different link (a fresh sign-in URL) withdraws the open form and files a new one.
