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
| sends `X-Client-Capabilities: connect` | `{"connect": {provider, name, scopes_words, seat, expires_at, account_masked}, "options": []}` | gateway: `{url, label, kind: "connect", provider}`; API: `{url, label}` | `[]` |
| any other | `{"read_only": true, "fail_safe": true, "options": [], "notice": "..."}` | `{url, label}` (the plain link below) | `[]` |

`account_masked` is the expected account with all but its first letter hidden (`r•••@example.com`). The card's
expected account, its domain and its OAuth client NAME are never served, on any route.

- Gateway: through its one chokepoint (`gate_menu_rows_for_client`): `GET /pending-approvals`, `GET /attention`,
  `GET /approvals/{id}`. `GET /gateway/capabilities` lists `"connect"` in `features`.
- Web (the API): `approval.py pending --json` carries the masked form; `GET /api/approvals/unified` (and legacy
  `GET /api/approvals`), `GET /api/approvals/unified/{id}/card` and `GET /api/agents/{seat}/decisions` gate it by the
  same capability header (api/src/lib/connectCard.ts). The API does not serve `link.kind` yet.

`link.url` is always the plain start: `https://<gateway host>/connect/<provider>/start?card=<id>`. It works from a
browser on the tailnet signed in as the owner (below), so a client that ignores `kind` can still connect.

## The routes

| Route | Scope | Authority | Answer |
|---|---|---|---|
| `POST /connect/<provider>/start` `{card, client?: "app"\|"web"}` | `approve`, then an operator device only | the bearer, under the same rule as `POST /secret-submit`: the fleet bearer or a device holding `owner` or `admin` (a service token with `approve` gets 403 `not_admin`) | `{ok, launch_url, episode, expires_at}`; 404 not a live connect card, 409 `already_connected`, 410 `expired`, 503 `not_configured` / `client_missing` |
| `GET /connect/<provider>/start?t=<launch>` | public (route sense) | the single-use launch token (120 s) | 302 to the provider + the binding cookie; 400 / 410 page; 429 over the rate limit |
| `GET /connect/<provider>/start?card=<id>` | public (route sense) | a loopback peer sending `Tailscale-User-Login` with an admin login of `state/tailscale-users` (see "What the ?card= check trusts") | as `?t=`; 403 page otherwise |
| `GET /connect/<provider>/callback?code&state` | public (route sense) | the single-use state plus the binding cookie | see below; 429 over the rate limit |
| `GET /connect/episodes/<id>` | `read` | the bearer | `{ok, episode, state: pending\|opened\|ok\|failed\|expired, reason?, account_masked?, expires_at, provider, card_id}` |

Every `/connect/*` route answers 404 to a request carrying `Tailscale-Funnel-Request`: the callback is
tailnet-only.

The two public routes do bounded work: each answers at most 60 requests a minute per tailnet login per gateway process
(then a 429 page, before any store work; requests with no login share one bucket, so a peer cannot lock the owner
out), and an episode is found by a file named after the launch token's or the state's hash,
never by reading every episode.

### What the ?card= check trusts

The gateway listens on 127.0.0.1, and Tailscale Serve reaches it from there with `Tailscale-User-Login` set (Serve
drops a copy a client sent). The gateway cannot tell Serve from any other local process: **any process on the
gateway's machine (any seat, any local proxy) can send that header and pass the owner check.** What it gets is the
start of a sign-in, nothing more: the callback still needs the provider to vouch, in a signed id_token, for the
card's exact account (and domain), so no one can connect an account other than the card's.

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
then the card again (still pending and unexpired, or the callback fails `card_closed`, `already_connected` when
another episode connected it), then the store.

## Storage and refresh

- The refresh token is stored by `secret_store.store_connected` as `<data_dir>/state/secrets/<seat>/<NAME>` (0600),
  kind `oauth_refresh`, together with the card's answer (or neither). The value is
  `{refresh_token, provider, client_ref, scopes, account, hd, obtained_at}`.
- `secret_read.py` / `secret_store.read` refuse kind `oauth_refresh`. A seat gets an access token with
  `scripts/connect_token.py <NAME>` (pipe only, own seat); `scripts/oauth_tokens.py` is the one refresh owner. The
  store lock is never held across the provider call: it reads under the lock, refreshes with no lock held, then
  records under the lock with a fingerprint compare (a token someone else changed meanwhile is kept, and an
  invalid_grant for the old one is retried once with the new one). Access tokens live in memory only; a new refresh
  token rotates the file; `invalid_grant` marks it dead and files at most one re-Connect card per NAME per 24 h.
- `scripts/connect_revoke.py <NAME>` calls the provider's revoke endpoint first, for NAME and its `.prev`, with no
  lock held. Confirmed (a 200, or a 400 `invalid_token`: the token is already dead, e.g. a `.prev` after a
  re-Connect): the file is deleted. All confirmed: `revoked`, exit 0. Any not confirmed: exit 6, `revoke_failed`, the
  unconfirmed files (or our copy, when a new Connect replaced the file meanwhile) are kept aside at 0600 (`.<file>.revoke-pending-<stamp>-<hex>`) and the secret-store sweep retries them,
  deleting on success. Either way the seat can no longer use NAME and any open card for it is withdrawn.

### Known limits

- A refresh token the server got but did not store (the losing episode when two finish for one card, or a card
  withdrawn or expired during the sign-in) is dropped, not revoked: Google's revoke ends the whole grant for that
  client and account, which would also end a token stored for the same account.
- The `.prev` left by a rotation or a re-Connect stays valid at the provider until `connect_revoke.py` (which
  revokes it too) or the provider expires it.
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
provider_error | exchange_failed | already_connected | card_closed | store_failed`, `stored {fp, kind:
oauth_refresh, surface: connect | refresh}`, `token_refreshed {fp}`, `token_dead {reason}`, `reconnect_carded`,
`revoked {fp, provider_status, files | retried}`, `revoke_failed {fp, provider_status}`, `read_refused`. None
carries a code, state, token, verifier or nonce.
