# One-button Connect (server, Phase 1)

Status: server (scripts + gateway). The iOS, macOS and web clients draw it in their own changes. Additive to
[card-links-and-secret-forms.md](card-links-and-secret-forms.md): every rule there still holds.

## Why

Connecting an account (Gmail for the intake reader first) used to mean a pasted code or an ssh tunnel. With
Connect the operator taps one button, signs in with the provider in the system sign-in sheet, and the refresh token
lands in the secret store by reference. The code, the client secret and the tokens never reach a client, the chat,
a card, a log or an error.

## `link.kind` (additive to the link object)

The link object is still `{url, label}` with every rule of the card-links note. Three optional keys:

| Key | Values | Meaning |
|---|---|---|
| `kind` | `connect` \| `web` \| `external`, or absent | Absent: the system browser, exactly as before. `connect`: run the Connect flow below. `web`: an in-app browser or SFSafariViewController. `external`: the system browser. |
| `provider` | a provider id (`google`) | Only with `kind: connect`. |
| `signin` | `true` \| `false` | The page is a sign-in page: never load it in a WKWebView. |

Checked on write (scripts/card_link.py `validate`: a bad value is refused) and again on serve (`served`: an unknown
kind is dropped back to no kind, with its provider; a bad `signin` is dropped). A client that does not know a key
ignores it (Swift `Codable` skips unknown keys), so a pre-Connect client opens `url` in the system browser.

## The connect card (`kind: "connect"`)

Filed by `scripts/connect_request.py` (authorship-guarded, like secret_request.py):

```
connect_request.py --from <seat> --provider google --name GMAIL_TOKEN_A --scopes gmail.readonly \
    --account reader@example.com --hd example.com [--client GOOGLE_CLIENT_A]
```

`--account` is the ONE account the sign-in must be; `--hd` the Workspace domain the token must carry, or
`--consumer` for an account with none. One open card per seat and NAME; it expires after 24 h. It is answered only
by the server once the token is stored (answer `connected`): a tap is refused (`POST /approval-answers` answers 423,
and the store's `record_answer` refuses it).

What a client receives depends on the capability it sends:

| Client | `menu` | top-level `link` | `options` |
|---|---|---|---|
| sends `X-Client-Capabilities: connect` | `{"connect": {provider, name, scopes_words, seat, expires_at}, "options": []}` | `{url, label, kind: "connect", provider}` | `[]` |
| any other | `{"read_only": true, "fail_safe": true, "options": [], "notice": "..."}` | `{url, label}` (the plain link below) | `[]` |

Served through the gateway's one chokepoint (`gate_menu_rows_for_client`): `GET /pending-approvals`,
`GET /attention`, `GET /approvals/{id}`. The card's expected account and its OAuth client NAME are never served.
`GET /gateway/capabilities` lists `"connect"` in `features`.

`link.url` is always the plain start: `https://<gateway host>/connect/<provider>/start?card=<id>`. It works from a
browser on the tailnet signed in as the owner (below), so a client that ignores `kind` can still connect.

## The routes

| Route | Scope | Authority | Answer |
|---|---|---|---|
| `POST /connect/<provider>/start` `{card, client?: "app"\|"web"}` | `approve` | the bearer | `{ok, launch_url, episode, expires_at}`; 404 not a live connect card, 409 `already_connected`, 410 `expired`, 503 `not_configured` / `client_missing` |
| `GET /connect/<provider>/start?t=<launch>` | public (route sense) | the single-use launch token (120 s) | 302 to the provider + the binding cookie; 400 / 410 page |
| `GET /connect/<provider>/start?card=<id>` | public (route sense) | the request came through Tailscale Serve (a loopback peer) with `Tailscale-User-Login` an admin login of `state/tailscale-users` | as `?t=`; 403 page otherwise |
| `GET /connect/<provider>/callback?code&state` | public (route sense) | the single-use state plus the binding cookie | see below |
| `GET /connect/episodes/<id>` | `read` | the bearer | `{ok, episode, state: pending\|opened\|ok\|failed\|expired, reason?, account_masked?, expires_at, provider, card_id}` |

Every `/connect/*` route answers 404 to a request carrying `Tailscale-Funnel-Request`: the callback is
tailnet-only.

### The app flow

1. `POST /connect/google/start {card}` with the device bearer.
2. Open `launch_url` in `ASWebAuthenticationSession(callbackURLScheme: "orchestraos")`.
3. The gateway ends the flow with a 302 to `orchestraos://connect/done?episode=<id>&result=ok|failed`. It carries no
   secret and is only a hint.
4. Read `GET /connect/episodes/<id>` for the outcome (also after a cancelled session: the callback may still have
   landed).

### The web flow

`client: "web"` on the start. The callback answers a page; when `dashboard_origin` is configured the page posts
`{type: "orchestra-connect", episode, result}` to `window.opener` at that origin only (never `*`). Poll the episode
route as the source of truth.

### The callback's checks, in order

The state (burned by its first use, pass or fail), the 10-minute expiry, the `__Host-connect` cookie (an HMAC of the
state; HttpOnly, Secure, SameSite=Lax, Path=/), the provider's `error`, the token exchange (the code, the client,
the exact redirect and the PKCE S256 verifier, server to server), the id_token (RS256 against the provider's JWKS;
iss, aud, exp, nonce, email_verified; email == the card's account; hd == the card's domain, and a consumer card
refuses a token with an hd), the granted scopes (a grant missing one is failed, never narrowed), the refresh token,
then the store.

## Storage and refresh

- The refresh token is stored by `secret_store.store_connected` as `<data_dir>/state/secrets/<seat>/<NAME>` (0600),
  kind `oauth_refresh`, together with the card's answer (or neither). The value is
  `{refresh_token, provider, client_ref, scopes, account, hd, obtained_at}`.
- `secret_read.py` / `secret_store.read` refuse kind `oauth_refresh`. A seat gets an access token with
  `scripts/connect_token.py <NAME>` (pipe only, own seat); `scripts/oauth_tokens.py` is the one refresh owner
  (under the store lock; access tokens in memory only; a new refresh token rotates the file; `invalid_grant` marks
  it dead and files at most one re-Connect card per NAME per 24 h).
- `scripts/connect_revoke.py <NAME>` revokes at the provider, moves the token aside and withdraws any open card.
- Episodes live in `<data_dir>/state/secrets/.connect/` (0700 / 0600, no symlink followed, the store lock): the
  launch token and the state are kept only as hashes; the verifier and nonce are dropped when the episode ends.

## Install config

`<data_dir>/state/connect.json` (an environment variable wins):

| Key | Env | Meaning |
|---|---|---|
| `base_url` | `ORCHESTRA_CONNECT_BASE_URL` | `https://<gateway host>[:port]`; the redirect URI registered on the client is `<base_url>/connect/<provider>/callback`, exactly. No Connect without it. |
| `client_seat` | `ORCHESTRA_CONNECT_CLIENT_SEAT` | the secret-store seat holding the OAuth clients (default `orchestra-connect`) |
| `dashboard_origin` | `ORCHESTRA_CONNECT_DASHBOARD_ORIGIN` | the only target of the callback page's postMessage |
| `providers.<id>.client_name` | | the client NAME a card uses when it names none |

Each install brings its own OAuth client (for Google: a Web application client, Internal for a Workspace org),
entered once through the secure form:
`secret_request.py --from orchestra-connect --name GOOGLE_CLIENT_A --kind api_key --fields client_id,client_secret`.

## Audit (`<data_dir>/state/secrets/audit.jsonl`)

`connect_started {episode, seat, provider, scopes, device, card_id}`, `connect_launched {episode, provider, via}`,
`connect_callback {result, provider, episode?, stage?}` with result `ok | launch_unknown | state_unknown |
state_used | expired | cookie_mismatch | identity_mismatch | account_mismatch | hd_mismatch | scope_narrowed |
provider_error | exchange_failed | already_connected | store_failed`, `stored {fp, kind: oauth_refresh, surface:
connect | refresh}`, `token_refreshed {fp}`, `token_dead {reason}`, `reconnect_carded`, `revoked {fp}`,
`read_refused`. None carries a code, state, token, verifier or nonce.
